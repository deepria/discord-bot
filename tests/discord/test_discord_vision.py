from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from rio_bot.config import Settings
from rio_bot.store import Store
from rio_bot.web_bot import RioClient

from rio_bot.ai.vision import CURRENT_VISUAL_INPUTS
from rio_bot.discord.vision import VisionLimits, collect_visual_inputs

PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 16
GIF = b"GIF89a" + b"x" * 16


class FakeHistoryChannel:
    def __init__(self, messages):
        self.messages = messages
        self.id = 10

    def history(self, **kwargs):
        async def rows():
            for message in self.messages:
                yield message
        return rows()


@pytest.mark.asyncio
async def test_collects_image_attachment_and_ignores_non_image_attachment():
    image = NS(
        size=len(PNG),
        content_type="image/png",
        filename="screen.png",
        read=AsyncMock(return_value=PNG),
    )
    text = NS(
        size=20,
        content_type="text/plain",
        filename="note.txt",
        read=AsyncMock(return_value=b"not an image"),
    )
    message = NS(content="리오야 이거 봐", attachments=[image, text], stickers=[])

    visuals = await collect_visual_inputs(message)

    assert len(visuals) == 1
    assert visuals[0].source == "attachment"
    assert visuals[0].name == "screen.png"
    assert visuals[0].mime_type == "image/png"
    text.read.assert_not_awaited()


@pytest.mark.asyncio
async def test_collects_custom_emoji_once_and_raster_sticker():
    urls = []

    async def downloader(url):
        urls.append(url)
        return GIF if "/emojis/123." in url else PNG

    sticker = NS(
        name="리오 스티커",
        url="https://cdn.discordapp.com/stickers/456.png",
        format=NS(name="png"),
    )
    message = NS(
        content="리오야 <:rio_test:123> <:rio_test:123>",
        attachments=[],
        stickers=[sticker],
    )

    visuals = await collect_visual_inputs(message, downloader=downloader)

    assert [(v.source, v.name) for v in visuals] == [
        ("emoji", "rio_test"),
        ("sticker", "리오 스티커"),
    ]
    assert len([url for url in urls if "/emojis/123." in url]) == 1
    assert visuals[0].mime_type == "image/gif"
    assert visuals[1].mime_type == "image/png"


@pytest.mark.asyncio
async def test_source_quotas_are_independent_and_skip_extra_downloads():
    attachments = [
        NS(
            size=len(PNG),
            content_type="image/png",
            filename=f"screen-{index}.png",
            read=AsyncMock(return_value=PNG),
        )
        for index in range(3)
    ]
    stickers = [
        NS(
            name=f"sticker-{index}",
            url=f"https://cdn.discordapp.com/stickers/{100 + index}.png",
            format=NS(name="png"),
        )
        for index in range(3)
    ]
    content = "리오야 " + " ".join(
        f"<:emoji_{index}:{200 + index}>" for index in range(5)
    )
    message = NS(content=content, attachments=attachments, stickers=stickers)
    urls = []

    async def downloader(url):
        urls.append(url)
        return PNG

    visuals = await collect_visual_inputs(
        message,
        limits=VisionLimits(attachments=1, emojis=3, stickers=2),
        downloader=downloader,
    )

    assert [v.source for v in visuals] == [
        "attachment",
        "emoji",
        "emoji",
        "emoji",
        "sticker",
        "sticker",
    ]
    assert attachments[0].read.await_count == 1
    attachments[1].read.assert_not_awaited()
    attachments[2].read.assert_not_awaited()
    assert len([url for url in urls if "/emojis/" in url]) == 3
    assert len([url for url in urls if "/stickers/" in url]) == 2


def test_vision_limits_follow_runtime_settings():
    limits = VisionLimits.from_settings(Settings(
        "test",
        "test",
        vision_max_attachments=2,
        vision_max_emojis=15,
        vision_max_stickers=5,
    ))

    assert limits == VisionLimits(attachments=2, emojis=15, stickers=5)


@pytest.mark.asyncio
async def test_lottie_sticker_is_not_sent_as_image():
    sticker = NS(
        name="animated",
        url="https://cdn.discordapp.com/stickers/789.json",
        format=NS(name="lottie"),
    )
    downloader = AsyncMock(return_value=PNG)
    message = NS(content="리오야", attachments=[], stickers=[sticker])

    assert await collect_visual_inputs(message, downloader=downloader) == []
    downloader.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("with_history", [False, True], ids=["image-only-dm", "guild-reply"])
async def test_only_current_visuals_reach_llm(with_history):
    observed = []

    async def answer(*args, **kwargs):
        observed.extend(CURRENT_VISUAL_INPUTS.get())
        return "사진은 잘 보여."

    llm = NS(
        answer=AsyncMock(side_effect=answer),
        summarize=AsyncMock(),
        summarize_shared=AsyncMock(),
        close=AsyncMock(),
    )
    store = Store(":memory:")
    bot = RioClient(Settings("test", "test", cooldown=0), store=store, llm=llm)
    bot._connection.user = NS(id=99)
    channel = MagicMock()
    channel.id = 10
    channel.send = AsyncMock(return_value=NS(id=1000))
    channel.typing.return_value.__aenter__ = AsyncMock(return_value=None)
    channel.typing.return_value.__aexit__ = AsyncMock(return_value=None)
    author = NS(
        id=100,
        bot=False,
        display_name="사용자",
        guild_permissions=NS(manage_guild=False),
    )
    attachment = NS(
        size=len(PNG),
        content_type="image/png",
        filename="photo.png",
        read=AsyncMock(return_value=PNG),
    )
    message = NS(
        id=1,
        content="리오야",
        author=author,
        guild=None,
        channel=channel,
        mentions=[],
        webhook_id=None,
        attachments=[attachment],
        stickers=[],
    )

    if with_history:
        guild = NS(id=1, emojis=[], me=NS(), default_role=NS())
        message.guild = guild
        message.content = "리오야 이 사진 봐"
        message.type = discord.MessageType.reply
        old_images = []
        old_messages = []
        for old_id, filename in [(2, "reply.png"), (3, "recent.png")]:
            image = NS(
                size=len(PNG), content_type="image/png", filename=filename,
                read=AsyncMock(return_value=PNG),
            )
            old_images.append(image)
            old_messages.append(NS(**(vars(message) | {"id": old_id, "attachments": [image]})))
        message.reference = NS(resolved=old_messages[0], channel_id=channel.id)
        channel.history.side_effect = FakeHistoryChannel(old_messages[1:]).history

    try:
        await bot.on_message(message)
        llm.answer.assert_awaited_once()
        assert len(observed) == 1
        assert observed[0].source == "attachment"
        assert observed[0].name == "photo.png"
        if with_history:
            for image in old_images:
                image.read.assert_not_awaited()
        else:
            assert message.content == "리오야"
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_collects_explicit_reply_visual_with_metadata():
    reply_image = NS(
        size=len(PNG),
        content_type="image/png",
        filename="reply.png",
        read=AsyncMock(return_value=PNG),
    )
    replied = NS(
        id=2,
        content="이 사진",
        author=NS(id=100, display_name="사용자", name="user"),
        attachments=[reply_image],
        stickers=[],
        channel=NS(id=10),
    )
    message = NS(
        id=3,
        content="리오야 이거 봐",
        author=NS(id=100, display_name="사용자", name="user"),
        attachments=[],
        stickers=[],
        reference=NS(resolved=replied, channel_id=10),
        channel=NS(id=10),
    )

    visuals = await collect_visual_inputs(message, include_reply=True, allowed_reply_author_id=100)

    assert len(visuals) == 1
    assert visuals[0].context_kind == "replied_message"
    assert visuals[0].reference_strength == "explicit_reply"
    assert visuals[0].message_id == "2"
    assert "답장 대상 메시지" in visuals[0].label(1)


@pytest.mark.asyncio
async def test_recent_visual_collection_respects_filter_and_limits():
    allowed_image = NS(
        size=len(PNG),
        content_type="image/png",
        filename="allowed.png",
        read=AsyncMock(return_value=PNG),
    )
    skipped_image = NS(
        size=len(PNG),
        content_type="image/png",
        filename="skipped.png",
        read=AsyncMock(return_value=PNG),
    )
    allowed = NS(
        id=10,
        content="리오야 전에 보낸 사진",
        author=NS(id=100, display_name="사용자", name="user"),
        webhook_id=None,
        attachments=[allowed_image],
        stickers=[],
    )
    skipped = NS(
        id=9,
        content="일반 잡담 사진",
        author=NS(id=200, display_name="다른 사용자", name="other"),
        webhook_id=None,
        attachments=[skipped_image],
        stickers=[],
    )
    message = NS(
        id=11,
        content="리오야 아까 사진 다시 봐줘",
        author=NS(id=100, display_name="사용자", name="user"),
        attachments=[],
        stickers=[],
        channel=FakeHistoryChannel([skipped, allowed]),
    )

    visuals = await collect_visual_inputs(
        message,
        include_recent=True,
        recent_filter=lambda old: getattr(old.author, "id", None) == 100,
        recent_message_limit=1,
    )

    assert len(visuals) == 1
    assert visuals[0].context_kind == "recent_channel_message"
    assert visuals[0].name == "allowed.png"
    allowed_image.read.assert_awaited_once()
    skipped_image.read.assert_not_awaited()
