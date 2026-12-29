import json
from base64 import b64decode
from io import BytesIO
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from urllib.parse import unquote

import httpx
import nonebot
import pytest
from nonebot.adapters.onebot.v11 import GroupMessageEvent, PrivateMessageEvent
from nonebot.exception import FinishedException
from PIL import Image


@pytest.fixture(scope="session")
def plugin(tmp_path_factory):
    path = tmp_path_factory.mktemp("tarot") / "cards"
    nonebot.init(
        driver="~none",
        tarot_path=str(path),
        nickname=set(),
        chain_reply=True,
        tarot_auto_update=False,
    )
    return nonebot.require("nonebot_plugin_tarot")


async def test_startup(plugin, monkeypatch):
    config = plugin.config
    download = AsyncMock()
    monkeypatch.setattr(config, "download_url", download)
    await config.tarot_version_check()
    download.assert_not_awaited()
    assert config.tarot_config.tarot_path.is_dir()
    assert plugin.tarot_manager.tarot_json.is_file()
    assert plugin.tarot_manager.is_chain_reply


async def test_auto_update(plugin, tmp_path, monkeypatch):
    config = plugin.config
    monkeypatch.setattr(config, "__file__", str(tmp_path / "config.py"))
    monkeypatch.setattr(config.tarot_config, "tarot_auto_update", True)
    path = tmp_path / "tarot.json"
    original = plugin.tarot_manager.tarot_json.read_text(encoding="utf-8")
    path.write_text(original, encoding="utf-8")
    data = json.loads(original)
    newer = dict(data, version=data["version"] + 1)
    download = AsyncMock(side_effect=[None, {"version": newer["version"]}, newer, data])
    monkeypatch.setattr(config, "download_url", download)

    for expected in (data, data, newer, newer):
        await config.tarot_version_check()
        assert json.loads(path.read_text(encoding="utf-8")) == expected
    download.assert_awaited_with("tarot.json", is_json=True)


@pytest.mark.parametrize("reverse", [False, True])
async def test_single_card(plugin, tmp_path, monkeypatch, reverse):
    source = plugin.data_source
    monkeypatch.setattr(source.tarot_config, "tarot_path", tmp_path)
    monkeypatch.setattr(source, "pick_theme", lambda: "BilibiliTarot")
    monkeypatch.setattr(source.random, "sample", lambda cards, n: cards[:n])
    monkeypatch.setattr(source.random, "random", lambda: 0.8 if reverse else 0.2)
    card_dir = tmp_path / "BilibiliTarot" / "MajorArcana"
    card_dir.mkdir(parents=True)
    image = Image.new("RGB", (1, 2), "white")
    image.putpixel((0, 0), (255, 0, 0))
    image.save(card_dir / "0-愚者.png")

    message = await source.tarot_manager.onetime_divine()
    assert ("愚者逆位" if reverse else "愚者正位") in message.extract_plain_text()
    assert message[-1].type == "image"
    encoded = message[-1].data["file"]
    assert encoded.startswith("base64://")
    with Image.open(BytesIO(b64decode(encoded.split("://", 1)[1]))) as sent:
        assert sent.format == "PNG"
        assert sent.getpixel((0, int(reverse))) == (255, 0, 0)


@pytest.mark.parametrize(
    "theme, suffix",
    [
        ("BilibiliTarot", ".png"),
        ("TouhouTarot", ".jpg"),
    ],
)
async def test_download_and_cache(plugin, monkeypatch, theme, suffix):
    config = plugin.config
    calls = []
    image = BytesIO()
    Image.new("RGB", (2, 2)).save(image, "JPEG" if suffix == ".jpg" else "PNG")

    def handle(request):
        calls.append(unquote(request.url.path))
        if len(calls) <= 3:
            return httpx.Response(503)
        if len(calls) == 4:
            return httpx.Response(200, content=b"<html>Error</html>")
        return httpx.Response(200, content=image.getvalue())

    client = httpx.AsyncClient
    monkeypatch.setattr(
        config.httpx, "AsyncClient", lambda: client(transport=httpx.MockTransport(handle))
    )
    args = (theme, "MajorArcana", "0-愚者")
    assert await config.get_tarot(*args) is None
    assert await config.get_tarot(*args) is None
    assert await config.get_tarot(*args) == image.getvalue()
    assert await config.get_tarot(*args) == image.getvalue()
    assert len(calls) == 5
    assert calls[-1].endswith(f"/resource/{theme}/MajorArcana/0-愚者{suffix}")


@pytest.mark.parametrize("group", [False, True])
async def test_divine(plugin, monkeypatch, group):
    source = plugin.data_source
    monkeypatch.setattr(source, "pick_theme", lambda: "BilibiliTarot")
    monkeypatch.setattr(source.random, "choice", lambda options: options[0])
    monkeypatch.setattr(
        source.tarot_manager,
        "_get_text_and_image",
        AsyncMock(return_value=(True, source.Message("正位"))),
    )
    matcher = SimpleNamespace(send=AsyncMock(), finish=AsyncMock(side_effect=FinishedException))
    bot = SimpleNamespace(self_id="123", send_group_forward_msg=AsyncMock())
    fields: dict[str, Any] = {
        "time": 1,
        "self_id": 123,
        "post_type": "message",
        "user_id": 456,
        "message_id": 1,
        "message": "占卜",
        "raw_message": "占卜",
        "font": 0,
        "sender": {"user_id": 456},
    }

    if group:
        event = GroupMessageEvent(message_type="group", sub_type="normal", group_id=789, **fields)
        await source.tarot_manager.divine(bot, matcher, event)
        bot.send_group_forward_msg.assert_awaited_once()
        kwargs = bot.send_group_forward_msg.await_args.kwargs
        assert kwargs["group_id"] == 789
        assert len(kwargs["messages"]) == 3
        assert kwargs["messages"][0]["data"]["name"] == "Bot"
    else:
        event = PrivateMessageEvent(message_type="private", sub_type="friend", **fields)
        with pytest.raises(FinishedException):
            await source.tarot_manager.divine(bot, matcher, event)
        matcher.finish.assert_awaited_once()
        bot.send_group_forward_msg.assert_not_awaited()
