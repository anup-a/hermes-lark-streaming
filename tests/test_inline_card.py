"""card.inline_cards：正文里的 ```lark-card 代码块变成交互卡片元素."""

from __future__ import annotations

import json
import sys
from unittest.mock import create_autospec

import pytest

from hermes_lark_streaming.config import Config
from hermes_lark_streaming.controller import StreamCardController
from hermes_lark_streaming.feishu import FeishuClient
from hermes_lark_streaming.streaming import inline_card

CITY_CARD = {
    "schema": "2.0",
    "header": {"title": {"tag": "plain_text", "content": "Plan a trip"}, "template": "blue"},
    "body": {"elements": [
        {"tag": "markdown", "content": "Where do you want to go?"},
        {"tag": "select_static", "placeholder": {"tag": "plain_text", "content": "Choose a city"},
         "options": [{"text": {"tag": "plain_text", "content": "Tokyo"}, "value": "tokyo"}],
         "behaviors": [{"type": "callback", "value": {"action": "pick_city"}}]},
    ]},
}
BAD_CARD = {"schema": "2.0", "body": {"elements": [{"tag": "bogus"}]}}

# A stand-in for `npx tsx src/cli.ts validate - --json`: same contract (JSON report, exit 1 if invalid).
FAKE_NPX = """#!{python}
import json, sys, time
data = sys.stdin.read()
if "SLOW" in data:
    time.sleep(5)
if "bogus" in data:
    print(json.dumps({{"valid": False, "errors": [
        {{"path": "body.elements[0].tag", "rule": "unknown_tag", "message": "unknown tag \\"bogus\\""}}]}}))
    sys.exit(1)
print(json.dumps({{"valid": True, "errors": [], "warnings": []}}))
"""


def block(card: object) -> str:
    return f"```lark-card\n{json.dumps(card, indent=1)}\n```"


@pytest.fixture
def validator(tmp_path, monkeypatch):
    """Fake catalog dir + fake npx on PATH, so the real subprocess path runs without node."""
    catalog, bin_dir = tmp_path / "catalog", tmp_path / "bin"
    (catalog / "src").mkdir(parents=True)
    (catalog / "src" / "cli.ts").write_text("// fake")
    bin_dir.mkdir()
    npx = bin_dir / "npx"
    npx.write_text(FAKE_NPX.format(python=sys.executable))
    npx.chmod(0o755)
    monkeypatch.setenv(inline_card.CATALOG_ENV, str(catalog))
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    return catalog


def make_controller(tmp_path, **card):
    client = create_autospec(FeishuClient, instance=True)
    client.cardkit_create.side_effect = [f"card-{n}" for n in range(1, 10)]
    client.reply_card_by_id.return_value = "message"
    client.send_card_to_chat.return_value = "message"
    return StreamCardController(Config(tmp_path, extra={"card": card}), client)


async def finish(c, text):
    await c.frame("t", "chat", "", reply_to="in", source_id="in")
    await c.frame("t", "chat", text, reply_to="in", source_id="in", finalize=True)
    return c._client.cardkit_update.await_args_list[-1].args[1]


def elements(card):
    return card["body"]["elements"]


# --- extraction -------------------------------------------------------------------------------

def test_extract_full_card_and_bare_array():
    text = f"Here you go.\n\n{block(CITY_CARD)}\nMore text.\n\n{block([{'tag': 'markdown', 'content': 'x'}])}"
    rest, blocks = inline_card.extract(text)
    assert "lark-card" not in rest and "Here you go." in rest and "More text." in rest
    assert [inline_card.parse(b)[0]["body"]["elements"][0]["tag"] for b in blocks] == ["markdown", "markdown"]
    assert inline_card.parse(blocks[1])[0]["schema"] == "2.0"  # bare array is wrapped into a card


def test_extract_drops_an_unfinished_block_and_parse_rejects_junk():
    rest, blocks = inline_card.extract('Text\n```lark-card\n{"schema": "2.0", "bo')
    assert rest == "Text" and blocks == []
    assert inline_card.parse("{not json")[0] is None
    assert "body" in inline_card.parse('{"schema": "2.0"}')[1]


def test_hidden_while_streaming():
    half = 'Answer\n```lark-card\n{"schema": "2.0", "body": {"elements": [{"tag": "but'
    assert '"schema"' not in inline_card.hide_while_streaming(half)
    assert inline_card.hide_while_streaming(half).endswith(inline_card.PLACEHOLDER)
    done = f"Answer\n{block(CITY_CARD)}\nafter"
    shown = inline_card.hide_while_streaming(done)
    assert "select_static" not in shown and "after" in shown


# --- validator --------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_validator_valid_invalid_timeout_and_missing(validator, tmp_path, monkeypatch):
    assert await inline_card.validate(CITY_CARD) == ""
    assert await inline_card.validate(BAD_CARD) == 'body.elements[0].tag: unknown tag "bogus"'
    slow = {"schema": "2.0", "body": {"elements": [{"tag": "markdown", "content": "SLOW"}]}}
    assert "timed out" in await inline_card.validate(slow, timeout=0.5)
    monkeypatch.setenv(inline_card.CATALOG_ENV, str(tmp_path / "nowhere"))
    assert "not found" in await inline_card.validate(CITY_CARD)


@pytest.mark.asyncio
async def test_validator_without_node_counts_as_invalid(validator, monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    assert "unavailable" in await inline_card.validate(CITY_CARD)


# --- controller -------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_block_is_hidden_in_streamed_frames(tmp_path):
    c = make_controller(tmp_path, inline_cards=True)
    await c.frame("t", "chat", "", reply_to="in", source_id="in")
    partial = 'Pick one:\n```lark-card\n{"schema": "2.0", "body": {"elem'
    await c.frame("t", "chat", partial, reply_to="in", source_id="in")
    await c._do_flush(c.turns["t"].session)
    streamed = c._client.cardkit_stream_element.await_args.args[2]
    assert "Pick one:" in streamed and '"schema"' not in streamed and "lark-card" not in streamed
    await c.close()


@pytest.mark.asyncio
async def test_valid_block_renders_into_the_answer_card(validator, tmp_path):
    c = make_controller(tmp_path, inline_cards=True)
    card = await finish(c, f"Let's plan it.\n\n{block(CITY_CARD)}")
    tags = [el["tag"] for el in elements(card)]
    assert "select_static" in tags
    assert "lark-card" not in json.dumps(card) and "Let's plan it." in json.dumps(card)
    assert card["header"]["title"]["content"] == "Plan a trip"  # answer card has no header: take the card's
    assert tags.index("select_static") < len(tags) - 1  # footer stays last


@pytest.mark.asyncio
async def test_card_header_becomes_a_line_when_the_answer_card_has_one(validator, tmp_path):
    c = make_controller(tmp_path, inline_cards=True, header={"enabled": True})
    card = await finish(c, f"Answer.\n{block(CITY_CARD)}")
    assert card["header"]["title"]["content"] != "Plan a trip"
    assert any(el.get("content") == "**Plan a trip**" for el in elements(card))


@pytest.mark.asyncio
async def test_invalid_block_keeps_text_and_adds_a_note(validator, tmp_path):
    c = make_controller(tmp_path, inline_cards=True)
    card = await finish(c, f"Text answer.\n{block(BAD_CARD)}")
    dumped = json.dumps(card, ensure_ascii=False)
    assert "Text answer." in dumped and "bogus" in dumped and '"tag": "bogus"' not in dumped
    assert any("Card dropped: body.elements[0].tag" in el.get("content", "") for el in elements(card))


@pytest.mark.asyncio
async def test_more_than_three_blocks_are_capped(validator, tmp_path):
    c = make_controller(tmp_path, inline_cards=True)
    card = await finish(c, "Four:\n" + "\n".join(block(CITY_CARD) for _ in range(4)))
    assert [el["tag"] for el in elements(card)].count("select_static") == 3
    assert "1 more skipped" in json.dumps(card)


@pytest.mark.asyncio
async def test_split_content_puts_the_card_on_the_answer_card(validator, tmp_path):
    c = make_controller(tmp_path, inline_cards=True, split_content=True)
    await c.frame("t", "chat", "", reply_to="in", source_id="in")
    payload = {"tool_name": "terminal", "tool_call_id": "one", "args": {"command": "ls"}}
    await c.observe("in", "tool_start", payload)
    await c.observe("in", "tool_end", {**payload, "duration_ms": 5})
    await c._do_flush(c.turns["t"].session)
    await c.frame("t", "chat", f"Done.\n{block(CITY_CARD)}", reply_to="in", source_id="in", finalize=True)
    answer = c._client.cardkit_create.await_args_list[1].args[0]
    work = c._client.cardkit_update.await_args_list[-1].args[1]
    assert "select_static" in [el["tag"] for el in elements(answer)]
    assert "lark-card" not in json.dumps(answer) and "select_static" not in json.dumps(work)


@pytest.mark.asyncio
async def test_option_off_leaves_the_block_as_text(validator, tmp_path):
    c = make_controller(tmp_path)
    card = await finish(c, f"Text.\n{block(CITY_CARD)}")
    assert "select_static" not in [el["tag"] for el in elements(card)]
    assert "lark-card" in json.dumps(card)


@pytest.mark.asyncio
async def test_static_reply_gets_the_card(validator):
    from hermes_lark_streaming.adapter import _with_inline_cards
    from hermes_lark_streaming.cardkit.builder import build_static_card

    card = await _with_inline_cards(build_static_card("Cron notice"), [json.dumps(CITY_CARD)])
    assert "select_static" in [el["tag"] for el in elements(card)]
    assert card["header"]["title"]["content"] == "Plan a trip"
