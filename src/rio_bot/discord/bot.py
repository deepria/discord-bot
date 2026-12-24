import asyncio
import logging
import sqlite3
import sys
import time
import weakref
from collections import deque
from contextlib import nullcontext
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import discord

from rio_bot.ai.audio_context import CURRENT_AUDIO_CONTEXT
from rio_bot.ai.chat_history_context import CURRENT_CHAT_HISTORY
from rio_bot.ai.egress_policy import filter_channel_context
from rio_bot.ai.forward_context import CURRENT_FORWARD_CONTEXT
from rio_bot.core.config import DEFAULT_BARE_CALL_TEXT
from rio_bot.core.message_provenance import (
    message_segments,
    observable_discord_text,
    split_inline_quotes,
)
from rio_bot.core.runtime_config import RuntimeSettings
from rio_bot.core.runtime_settings_service import apply_runtime_side_effects
from rio_bot.core.runtime_settings_snapshot import policy_snapshot

from .config import Settings
from .emoji_commands import EmojiCommands, EmojiRegistry
from .emojis import render_emojis
from .events import EventLogger, RuntimeStatusWriter, turn_event_fields
from .llm import LLM
from .memory_commands import MemoryCommands, MemoryMode
from .output_safety import neutralize_mentions
from .presence import PresenceController
from .recent import RecentMessages
from .routing import (
    Scope,
    chunks,
    is_automated_message,
    mentioned_user_ids,
    starts_with_other_bot_call,
    trigger_text,
)
from .settings_catalog import refresh_settings_catalog
from .store import Store

log = logging.getLogger("rio")
HELP = """호출: @봇 멘션, 핑을 켠 답장, 또는 메시지 맨 앞의 `리오야`
관리는 호출 뒤에 아래 문구를 붙여 주세요. Discord 슬래시 명령은 아닙니다.
`/기억` — 현재 채널의 내 요약과 개인 메모 확인
`/메모 내용` — 같은 서버 내 채널에서 공유할 내 메모 교체 (DM은 분리)
`/메모삭제` — 개인 메모만 삭제
`/기억삭제 확인` — 서버에서는 봇/서버 관리자만 내 기록 삭제·서버 단기 문맥 초기화; DM에서는 누구나 내 기억 삭제
`/서버기억` — 서버 공통 메모 확인
`/서버메모 내용` / `/서버메모삭제` — 서버 관리 권한으로 공통 메모 관리
공개 서버에서 같은 사용자가 나눈 대화는 DM에서 참고할 수 있어요. DM 기억은 서버로 넘어가지 않아요.
같은 채널의 일반 대화는 최근 문맥으로 잠시 보관할 수 있고, 호출 시 OpenAI에 함께 보내요.
장기 기억과 최근 채널 로그 읽기는 서로 독립적으로 켜고 끌 수 있어요.
최근 로그 읽기를 다시 켠 뒤 첫 호출에서는 현재 TTL 안의 Discord 최근 기록만 다시 채워요.
공개 채널에서 직접 호출한 발화만 같은 서버의 다른 사용자·채널에서 장기 기억으로 참고해요.
`/이모지 등록·목록·수정·삭제` — 봇 관리자 전용 (이미지 등록은 파일 첨부 가능)
일반 대화에서는 첨부파일·이미지·답장 원문을 읽지 못해요.
봇 관리자는 실제 슬래시 명령 /memory mode, /memory chatlog, /memory status로 설정을 제어할 수 있어요."""

def safe_allowed_mentions(*, allow_users: bool) -> discord.AllowedMentions:
    return discord.AllowedMentions(
        everyone=False,
        users=allow_users,
        roles=False,
        replied_user=False,
    )


def _bare_call_reply(scope: Scope, settings=None) -> str:
    return settings.bare_call_text if settings is not None else DEFAULT_BARE_CALL_TEXT


class RioClient(discord.Client):
    def __init__(self, settings: Settings, *, store=None, llm=None):
        intents = discord.Intents.default()
        intents.message_content = True
        intents.emojis_and_stickers = True
        super().__init__(intents=intents, allowed_mentions=discord.AllowedMentions.none(),
                         max_messages=None)
        self.settings = settings
        self.store = store or Store(settings.db_path, settings.history_turns)
        self.llm = llm or LLM(settings)
        self.events = EventLogger(settings.event_log_path, telemetry_path=settings.telemetry_db_path)
        status_path = (
            Path(settings.event_log_path).with_name("status.json")
            if settings.event_log_path
            else Path(settings.db_path).parent / "logs" / "status.json"
        )
        self.runtime_status = RuntimeStatusWriter(str(status_path))
        self.startup_settings = None
        self.startup_revision = None
        self.emoji_registry = EmojiRegistry(self, self.store)
        self.emoji_admin_ids = set(settings.bot_admin_ids)
        self.tree = discord.app_commands.CommandTree(self)
        self.emoji_commands = EmojiCommands(self)
        self.tree.add_command(MemoryCommands(self))
        self.locks = weakref.WeakValueDictionary()
        self.cooldowns = {}
        self.automated_reply_ids = deque(maxlen=512)
        self.recent = RecentMessages(budget=settings.channel_context_chars)
        self.channel_locks = weakref.WeakValueDictionary()
        self.slots = asyncio.Semaphore(settings.concurrency)
        self.pending_count = 0
        self.active_tasks = set()
        self.stopping = False
        self._close_task = None
        self._runtime_config_task = None
        self._settings_catalog_task = None
        self._presence = None
        self._presence_task = None
        self._policy_snapshot = None
        self.safe_allowed_mentions = safe_allowed_mentions(
            allow_users=settings.allow_user_mentions)

    def channel_lock(self, scope):
        key = (scope.realm, scope.channel_id)
        lock = self.channel_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self.channel_locks[key] = lock
        return lock

    async def setup_hook(self):
        info = await self.application_info()
        owner_id = info.team.owner_id if info.team else info.owner.id
        self.emoji_admin_ids.add(owner_id)
        await self.emoji_registry.catalog()
        await self.tree.sync()
        try:
            self._presence = PresenceController(self)
            self._presence_task = asyncio.create_task(self._presence.run())
        except Exception as exc:  # noqa: BLE001 - optional console control must not prevent Discord login.
            log.warning("Presence initialization failed (%s)", type(exc).__name__)
        if isinstance(self.settings, RuntimeSettings):
            self._policy_snapshot = policy_snapshot(self.settings.base)
            self._runtime_config_task = asyncio.create_task(self._watch_runtime_settings())

    async def _watch_runtime_settings(self):
        """Adopt control-plane DB writes in the live Discord process."""
        try:
            while not self.stopping:
                await asyncio.sleep(1)
                self.settings.reload()
                apply_runtime_side_effects(self, "channel_context_chars")
                current_policy_snapshot = policy_snapshot(self.settings.base)
                if current_policy_snapshot != self._policy_snapshot:
                    # A control-plane policy write may narrow context outside this event loop.
                    # Clearing all bounded context fails closed rather than retaining broad rows.
                    self.recent.clear_all()
                    self._policy_snapshot = current_policy_snapshot
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - keep the bot available if a DB refresh fails.
            log.warning("Runtime settings refresh stopped (%s)", type(exc).__name__)

    async def on_ready(self):
        if self._presence is not None:
            self._presence.connection_changed(True)
        self._publish_runtime_status(connected=True)
        if self.startup_revision is not None and self._settings_catalog_task is None:
            self._settings_catalog_task = asyncio.create_task(refresh_settings_catalog(self))
        if self.startup_settings is not None:
            startup = self.startup_settings
            for attempt in range(3):
                try:
                    startup.ready(self.startup_revision)
                except sqlite3.Error:
                    if attempt == 2:
                        log.error("Startup settings readiness could not be recorded")
                    else:
                        await asyncio.sleep(1)
                else:
                    self.startup_settings = None
                    break
        log.info(
            "Discord connected (id=%s provider=%s model=%s guilds=%s latency_ms=%s)",
            self.user.id,
            self.settings.provider,
            self.settings.model,
            len(self.guilds),
            self._latency_ms(),
        )

    async def on_disconnect(self):
        if self._presence is not None:
            self._presence.connection_changed(False)
        self._publish_runtime_status(connected=False)
        log.warning("Discord disconnected")

    async def on_resumed(self):
        if self._presence is not None:
            self._presence.connection_changed(True)
        self._publish_runtime_status(connected=True)

    def _latency_ms(self):
        latency = getattr(self, "latency", float("nan"))
        return round(latency * 1000, 1) if isinstance(latency, (float, int)) and latency >= 0 else None

    def _publish_runtime_status(self, *, connected: bool):
        values = {
            "connected": connected,
            "provider": self.settings.provider,
            "model": self.settings.model,
            "guild_count": len(self.guilds),
            "latency_ms": self._latency_ms(),
            "pending_requests": self.pending_count,
            "startup_revision": self.startup_revision,
        }
        self.runtime_status.write(**values)
        self.events.emit("discord_connection", **values)

    async def on_error(self, event, *args, **kwargs):
        # Discord's default handler prints message arguments and full tracebacks.
        exc_type, _, _ = sys.exc_info()
        log.exception(
            "Discord event failed: %s (%s)",
            event,
            exc_type.__name__ if exc_type else "unknown",
        )

    async def close(self):
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close_resources())
        await asyncio.shield(self._close_task)

    async def _close_resources(self):
        self.stopping = True
        presence = getattr(self, "_presence", None)
        if presence is not None:
            presence.connection_changed(False)
        self._publish_runtime_status(connected=False)
        try:
            presence_task = getattr(self, "_presence_task", None)
            if presence_task is not None:
                presence_task.cancel()
                await asyncio.gather(presence_task, return_exceptions=True)
            runtime_config_task = getattr(self, "_runtime_config_task", None)
            if runtime_config_task is not None:
                runtime_config_task.cancel()
                await asyncio.gather(runtime_config_task, return_exceptions=True)
            catalog_task = getattr(self, "_settings_catalog_task", None)
            if catalog_task is not None:
                catalog_task.cancel()
                await asyncio.gather(catalog_task, return_exceptions=True)
            if self.active_tasks:
                active = list(self.active_tasks)
                _, pending = await asyncio.wait(
                    active, timeout=self.settings.shutdown_grace_seconds)
                for task in pending:
                    task.cancel()
                await asyncio.gather(*active, return_exceptions=True)
        finally:
            await self._close_safely("LLM", self.llm.close)
            self._close_safely_sync("SQLite WAL checkpoint", self.store.checkpoint)
            self._close_safely_sync("SQLite", self.store.close)
            self._close_safely_sync("event logger", self.events.close)
            try:
                await super().close()
            except Exception as exc:  # noqa: BLE001 - shutdown must not leave the client running.
                log.warning("Discord client shutdown failed (%s)", type(exc).__name__)

    async def _close_safely(self, label, operation):
        try:
            await operation()
        except Exception as exc:  # noqa: BLE001 - continue closing remaining resources.
            log.warning("%s shutdown failed (%s)", label, type(exc).__name__)

    @staticmethod
    def _close_safely_sync(label, operation):
        try:
            operation()
        except Exception as exc:  # noqa: BLE001 - continue closing remaining resources.
            log.warning("%s shutdown failed (%s)", label, type(exc).__name__)

    async def send_text(self, channel, text):
        for part in chunks(neutralize_mentions(text), self.settings.chunk_limit):
            await channel.send(part, allowed_mentions=self.safe_allowed_mentions)

    @staticmethod
    def _management_text(text):
        return text is not None and text.startswith((
            "/이모지", "/도움말", "/기억", "/메모", "/서버기억", "/서버메모"))

    async def hydrate_recent_history(self, message, scope):
        """Backfill only the bounded recent window after restart or chat-log re-enable."""
        if scope.guild_id is None or not self.recent.needs_hydration(scope):
            return
        created_at = getattr(message, "created_at", None)
        history = getattr(message.channel, "history", None)
        if created_at is None or history is None:
            # Unit-test/minimal adapters may not expose Discord history. Avoid retry loops there.
            self.recent.mark_hydrated(scope)
            return

        after = created_at - timedelta(seconds=self.recent.ttl)
        try:
            async for old in history(
                limit=self.recent.limit,
                before=message,
                after=after,
                oldest_first=False,
            ):
                own_bot = self.user is not None and old.author.id == self.user.id
                automated = is_automated_message(old)
                historical_text = trigger_text(
                    old, self.user.id, self.settings.dm_always_reply, self.settings.call_prefixes)
                if self._management_text(historical_text) or not old.content:
                    continue
                historical_scope = Scope(
                    scope.guild_id, scope.channel_id, old.author.id, scope.public_at_capture)
                self.recent.add(
                    historical_scope,
                    old.id,
                    old.author.display_name,
                    observable_discord_text(old.content, triggered_text=historical_text),
                    role="assistant" if own_bot else "bot" if automated else "user",
                    unix_time=old.created_at.timestamp(),
                    direct_trigger=historical_text is not None,
                )
        except discord.HTTPException as exc:
            # Do not log message contents or channel data. Retry naturally on a later call.
            log.warning("Recent channel history backfill failed (%s)", type(exc).__name__)
            return
        self.recent.mark_hydrated(scope)

    async def command(self, message, scope, text):
        cmd, _, arg = text.partition(" ")
        arg = arg.strip()
        if cmd == "/이모지":
            return await self.emoji_commands.handle(message, arg)
        if cmd == "/도움말":
            return HELP
        if cmd == "/기억":
            summary, _ = self.store.summary(scope)
            return ("이 채널에서의 기억:\n" + (summary or "아직 요약된 기억이 없어요.") +
                    "\n\n개인 메모:\n" + (self.store.note(scope.user_note) or "없어요."))
        if cmd in {"/메모", "/서버메모"} and not MemoryMode(self.store.memory_mode(scope)).writes:
            return "현재 모드는 새 기억 저장이 꺼져 있어요. /memory mode로 변경해 주세요."
        if cmd == "/메모":
            if not arg or len(arg) > 1500:
                return "`리오야 /메모 내용` 형식으로 1~1500자를 입력해 주세요. 기존 메모를 교체해요."
            self.store.set_note(scope.user_note, arg)
            return "개인 메모를 저장했어요. 서버에서는 같은 서버의 다른 채널에서도 참고해요."
        if cmd == "/메모삭제":
            self.store.set_note(scope.user_note, "")
            return "개인 메모를 삭제했어요."
        if cmd == "/기억삭제":
            if (scope.guild_id is not None
                    and message.author.id not in self.emoji_admin_ids
                    and not message.author.guild_permissions.manage_guild):
                return "서버 단기 문맥 전체가 초기화되므로 봇 관리자 또는 서버 관리 권한이 필요해요."
            if arg != "확인":
                return ("내 기억을 삭제하려면 `리오야 /기억삭제 확인`을 보내 주세요."
                        + (" 현재 서버 전체의 단기 문맥도 초기화돼요." if scope.guild_id is not None else ""))
            self.store.forget(scope)
            self.recent.forget(scope)
            return "이 서버 또는 DM에서의 대화 기록, 자동 요약, 개인 메모를 삭제했어요."
        if cmd in {"/서버기억", "/서버메모", "/서버메모삭제"}:
            if scope.guild_id is None:
                return "서버에서만 사용할 수 있는 명령이에요."
            if cmd == "/서버기억":
                return self.store.note(scope.realm) or "서버 공통 메모가 없어요."
            if not message.author.guild_permissions.manage_guild:
                return "서버 관리 권한이 필요해요."
            if cmd == "/서버메모":
                if not arg or len(arg) > 1500:
                    return "1~1500자의 서버 공통 메모를 입력해 주세요. 서버 전체에서 참고해요."
                self.store.set_note(scope.realm, arg)
                return "서버 공통 메모를 교체했어요."
            self.store.set_note(scope.realm, "")
            return "서버 공통 메모를 삭제했어요."
        return None

    async def public_sources(self, user_id: int, guild_id: int | None = None):
        """Fail closed; only ordinary public text channels, with live membership checks."""
        if guild_id is None and not self.settings.public_memory_in_dm:
            return []
        allowed, members = [], {}
        for scope in self.store.public_candidates(user_id, guild_id):
            if (self.settings.allowed_guild_ids
                    and scope.guild_id not in self.settings.allowed_guild_ids):
                continue
            guild = self.get_guild(scope.guild_id)
            if guild is None or guild.unavailable:
                continue
            # Exclude all threads, voice chats and forum posts in v1, even public ones.
            channel = guild.get_channel(scope.channel_id)
            if not isinstance(channel, discord.TextChannel):
                continue
            public = channel.permissions_for(guild.default_role)
            if not (public.view_channel and public.read_message_history):
                continue
            if scope.guild_id not in members:
                try:
                    members[scope.guild_id] = await guild.fetch_member(user_id)
                except discord.HTTPException:
                    members[scope.guild_id] = None
            member = members[scope.guild_id]
            if member is None:
                continue
            permissions = channel.permissions_for(member)
            if not (permissions.view_channel and permissions.read_message_history):
                continue
            allowed.append(scope)
            if len(allowed) == 4:
                break
        return allowed

    def message_trigger(self, message, *, reply_author_id=None):
        reference_id = getattr(getattr(message, "reference", None), "message_id", None)
        if is_automated_message(message) and not self.settings.reply_to_external_bots:
            return None
        if is_automated_message(message) and reference_id in self.automated_reply_ids:
            # A bot can start a turn, but cannot keep replying to the resulting automated chain.
            return None
        return trigger_text(
            message, self.user.id, self.settings.dm_always_reply, self.settings.call_prefixes,
            always_reply_channel_ids=self.settings.always_reply_channel_ids,
            reply_author_id=reply_author_id,
            reply_to_rio=self.settings.reply_to_rio,
        )

    def record_recent_message(self, scope, message, text, *, direct_trigger, role="user"):
        self.recent.add(
            scope, message.id, message.author.display_name, text,
            direct_trigger=direct_trigger, role=role,
        )

    async def auto_reply_is_for_other(self, message, scope, text, reply_author_id, use_chat_log):
        if reply_author_id is not None and reply_author_id != scope.user_id:
            return reply_author_id != self.user.id
        if starts_with_other_bot_call(
            message, text, self.user.id, self.settings.other_bot_call_prefixes,
        ):
            return True

        classify = getattr(self.llm, "auto_reply_is_for_other", None)
        if classify is None or not text or len(text) > self.settings.input_limit:
            return False

        recent = []
        if use_chat_log:
            await self.hydrate_recent_history(message, scope)
            recent = filter_channel_context(
                self.recent.candidates(
                    scope,
                    message.id,
                    include=lambda row: (
                        row["role"] != "assistant"
                        or row["reply_target_user_id"] == str(scope.user_id)
                    ),
                ),
                scope.user_id,
                self.settings.external_context_policy,
            )
        async with self.slots:
            mentioned = mentioned_user_ids(text)
            return await classify(
                current={
                    "speaker_id": str(scope.user_id),
                    "speaker_name": message.author.display_name[:100],
                    "mentioned_user_ids": [
                        str(user.id) for user in message.mentions if user.id in mentioned
                    ][:10],
                    "content": text,
                },
                recent=recent,
            )

    async def on_message(self, message, *, reply_author_id=None):
        if self.stopping or not self.user:
            return
        guild_id = message.guild.id if message.guild else None
        if (guild_id is not None and self.settings.allowed_guild_ids
                and guild_id not in self.settings.allowed_guild_ids):
            return
        if message.author.id == self.user.id:
            return
        automated = is_automated_message(message)
        triggered_text = self.message_trigger(message, reply_author_id=reply_author_id)
        text = observable_discord_text(triggered_text) if triggered_text is not None else None
        authored_text, _ = split_inline_quotes(text) if text is not None else ("", "")
        if self.pending_count >= self.settings.pending_limit:
            return
        public_at_capture = False
        if guild_id is not None and isinstance(message.channel, discord.TextChannel):
            permissions = message.channel.permissions_for(message.guild.default_role)
            public_at_capture = permissions.view_channel and permissions.read_message_history
        scope = Scope(guild_id, message.channel.id, message.author.id, public_at_capture)
        self.events.emit(
            "discord_message_received",
            message_id=str(message.id),
            guild_id=str(guild_id) if guild_id is not None else None,
            channel_id=str(message.channel.id),
            user_id=str(message.author.id),
            invoked=bool(text is not None),
        )
        received_mode = MemoryMode(self.store.memory_mode(scope))
        received_chat_log = self.store.chat_log_enabled(scope)
        management = self._management_text(text)
        auto_reply = (
            not automated and guild_id is not None and text is not None
            and trigger_text(message, self.user.id, prefixes=self.settings.call_prefixes) is None
        )
        if text is not None:
            self.events.emit(
                "message_received",
                scope="guild" if guild_id is not None else "dm",
                management=bool(management),
                memory_mode=str(received_mode.value),
                chat_log=bool(received_chat_log),
                has_attachments=bool(getattr(message, "attachments", None)),
                has_stickers=bool(getattr(message, "stickers", None)),
            )
        # Recent chat context is independent from persistent memory and has its own switch.
        if guild_id is not None and received_chat_log and not management and not auto_reply:
            self.record_recent_message(
                scope, message, text if text is not None else message.content,
                direct_trigger=text is not None, role="bot" if automated else "user",
            )
        if text is None:
            return
        turn_id = str(uuid4())
        turn_started = time.monotonic()
        turn_context = None
        turn_telemetry = {}
        channel_lock = self.channel_lock(scope)
        # One lock per realm+user, including all channels, so /기억삭제 cannot race a response.
        key = scope.user_note
        cooldown_key = scope.channel if automated else key
        allowed_mentions = discord.AllowedMentions.none() if automated else self.safe_allowed_mentions
        reply_options = {"allowed_mentions": allowed_mentions}
        if automated:
            reply_options["reference"] = discord.MessageReference(
                message_id=message.id, channel_id=scope.channel_id, guild_id=guild_id,
                fail_if_not_exists=False,
            )
        lock = self.locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self.locks[key] = lock
        self.pending_count += 1
        task = asyncio.current_task()
        self.active_tasks.add(task)
        try:
            async with channel_lock, lock:
                mode = MemoryMode(self.store.memory_mode(scope))
                use_memory = not automated and received_mode.reads and mode.reads
                save_memory = not automated and received_mode.writes and mode.writes
                use_chat_log = received_chat_log and self.store.chat_log_enabled(scope)
                if self.store.seen(message.id):
                    return
                if automated and self.message_trigger(message, reply_author_id=reply_author_id) is None:
                    return
                if auto_reply:
                    skip = self.settings.auto_reply_skip_other and await self.auto_reply_is_for_other(
                        message, scope, authored_text, reply_author_id, use_chat_log,
                    )
                    if use_chat_log and not management:
                        self.record_recent_message(scope, message, text, direct_trigger=not skip)
                    if skip:
                        return
                self.events.emit(
                    "turn_started",
                    turn_id=turn_id,
                    scope="guild" if guild_id is not None else "dm",
                    use_memory=bool(use_memory),
                    save_memory=bool(save_memory),
                    use_chat_log=bool(use_chat_log),
                )
                self.events.emit(
                    "turn.started",
                    turn_id=turn_id,
                    operation="answer",
                    scope="guild" if guild_id is not None else "dm",
                )
                if len(text) > self.settings.input_limit:
                    await self.send_text(message.channel, self.settings.input_limit_reply_text.replace(
                        "{limit}", str(self.settings.input_limit)
                    ))
                    return
                if not automated:
                    command_reply = await self.command(message, scope, text)
                    if command_reply is not None:
                        await self.send_text(message.channel, command_reply)
                        return
                now = time.monotonic()
                self.cooldowns = {k: v for k, v in self.cooldowns.items()
                                  if now - v < self.settings.cooldown}
                if cooldown_key in self.cooldowns:
                    return
                has_explicit_context = bool(
                    CURRENT_FORWARD_CONTEXT.get() or CURRENT_AUDIO_CONTEXT.get()
                )
                # A filtered scene can look empty even though there was more than a bare call.
                if triggered_text and not text and not has_explicit_context:
                    return
                self.cooldowns[cooldown_key] = now
                if not text and not has_explicit_context:
                    if automated:
                        sent = await message.channel.send(
                            neutralize_mentions(self.settings.automated_bare_call_text), **reply_options
                        )
                        self.automated_reply_ids.append(sent.id)
                    else:
                        await self.send_text(message.channel, _bare_call_reply(scope, self.settings))
                    return
                if guild_id is not None and use_chat_log:
                    await self.hydrate_recent_history(message, scope)
                usage = getattr(self.llm, "usage", None)
                turn_context = (
                    usage.turn(turn_id)
                    if usage is not None and hasattr(usage, "turn")
                    else nullcontext({})
                )
                turn_telemetry = turn_context.__enter__()
                exchange = (usage.exchange("guild" if guild_id is not None else "dm")
                            if usage is not None and hasattr(usage, "exchange") else nullcontext())
                with exchange:
                    async with self.slots:
                        async with message.channel.typing():
                            memory_turn = self.store.memory_turn(scope)
                            sources = await self.public_sources(scope.user_id, guild_id) if use_memory else []
                            context = self.store.public_context(sources) if use_memory else []
                            emoji_catalog = await self.emoji_registry.catalog(message.channel)
                            request_started = time.monotonic()
                            self.events.emit(
                                "ai_request_started",
                                turn_id=turn_id,
                                message_id=str(message.id),
                                provider=self.settings.provider,
                                model=self.settings.model,
                            )
                            answer = await self.llm.answer(
                                self.store, scope, message.author.display_name, authored_text,
                                public_context=context,
                                channel_context=(self.recent.context(scope, message.id)
                                                 if guild_id is not None and use_chat_log else []),
                                use_memory=use_memory,
                                emoji_catalog=emoji_catalog,
                                message_segments=message_segments(text),
                                message_id=str(message.id))
                            self.events.emit(
                                "ai_request_completed",
                                turn_id=turn_id,
                                message_id=str(message.id),
                                duration_ms=round((time.monotonic() - request_started) * 1000),
                            )
                            history = CURRENT_CHAT_HISTORY.get()
                            reference_derived = has_explicit_context or (history is not None and history.used)
                            current = {e["id"] for e in await self.emoji_registry.catalog(message.channel)}
                            if not memory_turn.valid:
                                answer = self.settings.memory_reset_reply_text
                            answer = render_emojis(answer, [e for e in emoji_catalog if e["id"] in current])
                            answer = neutralize_mentions(answer)
                            if automated:
                                answer = discord.utils.escape_mentions(answer)
                            if not answer:
                                answer = neutralize_mentions(self.settings.empty_reply_text)
                            parts = chunks(answer, self.settings.chunk_limit)
                            sent = await message.channel.send(next(parts), **reply_options)
                            if automated:
                                self.automated_reply_ids.append(sent.id)
                            for part in parts:
                                if not memory_turn.valid:
                                    break
                                continuation = await message.channel.send(
                                    part, allowed_mentions=allowed_mentions)
                                if automated:
                                    self.automated_reply_ids.append(continuation.id)
                            save_memory = save_memory and memory_turn.valid
                            self.events.emit(
                                "discord_response_sent",
                                turn_id=turn_id,
                                message_id=str(message.id),
                                response_message_id=str(sent.id),
                                response_chars=len(answer),
                            )
                            if (guild_id is not None and use_chat_log and memory_turn.valid
                                    and not reference_derived):
                                self.recent.add(scope, sent.id, "리오", answer, role="assistant")
                            self.events.emit(
                                "turn_completed",
                                turn_id=turn_id,
                                scope="guild" if guild_id is not None else "dm",
                                saved_memory=bool(save_memory),
                                used_chat_log=bool(use_chat_log),
                            )
                        # Commit only after Discord delivery. Never memorize a failed model request.
                        if save_memory and authored_text:
                            self.store.add(
                                scope, message.id, authored_text, "" if reference_derived else answer,
                                turn_id=turn_id,
                                search_outcome=turn_telemetry.get("search_outcome"),
                            )
                            self.store.add_shared_call(
                                scope, message.id, message.author.display_name, authored_text)
                            for summarize in (self.llm.summarize, self.llm.summarize_shared):
                                try:
                                    await summarize(self.store, scope)
                                except Exception as exc:  # noqa: BLE001 - isolate summary failures; redact logs
                                    log.warning("Memory summary deferred (%s)", type(exc).__name__)
                            extract = getattr(self.llm, "extract_structured_memory", None)
                            if extract is not None:
                                try:
                                    result = await extract(self.store, scope)
                                    if result:
                                        self.events.emit(
                                            "structured_memory_shadow",
                                            turn_id=turn_id,
                                            memory_policy_version=result.get("policy_version"),
                                            candidate_count=result["candidates"],
                                            written_count=result["written"],
                                            rejected=result["rejected"],
                                        )
                                except Exception as exc:  # noqa: BLE001 - retain the reply path on shadow failure
                                    log.warning("Structured memory extraction deferred (%s)", type(exc).__name__)
                        elif not automated and memory_turn.valid:
                            self.store.invalidate_last_search_outcome(scope)
                self.events.emit(
                    "turn.completed",
                    **turn_event_fields(
                        turn_id,
                        turn_telemetry,
                        status="ok",
                        latency_ms=round((time.monotonic() - turn_started) * 1000),
                        memory_lifecycle="written" if save_memory else "not_requested",
                        provider=self.settings.provider,
                        model=self.settings.model,
                    ),
                )
        except discord.HTTPException as exc:
            log.warning("Discord delivery failed (%s)", type(exc).__name__)
            self.events.emit("turn_failed", turn_id=turn_id, error_type=type(exc).__name__, delivery=True)
            self.events.emit(
                "turn.failed",
                **turn_event_fields(
                    turn_id, turn_telemetry, status="error",
                    latency_ms=round((time.monotonic() - turn_started) * 1000),
                    memory_lifecycle="not_written", error_type=type(exc).__name__,
                    provider=self.settings.provider,
                    model=self.settings.model,
                ),
            )
        except Exception as exc:  # noqa: BLE001 - isolate event/summary failures; redact logs
            log.warning("Conversation failed (%s)", type(exc).__name__)
            self.events.emit(
                "turn_failed",
                turn_id=turn_id,
                error_type=type(exc).__name__,
                provider=getattr(exc, "provider", self.settings.provider),
                model=self.settings.model,
                timeout_phase=getattr(exc, "timeout_phase", None),
                provider_http_status=getattr(exc, "status_code", None),
                provider_error_code=getattr(exc, "error_code", None),
                delivery=False,
            )
            self.events.emit(
                "turn.failed",
                **turn_event_fields(
                    turn_id, turn_telemetry, status="error",
                    latency_ms=round((time.monotonic() - turn_started) * 1000),
                    memory_lifecycle="not_written", error_type=type(exc).__name__,
                    provider=self.settings.provider,
                    model=self.settings.model,
                ),
            )
            try:
                await self.send_text(message.channel, self.settings.error_reply_text)
            except discord.HTTPException:
                pass
        finally:
            if turn_context is not None:
                turn_context.__exit__(None, None, None)
            self.active_tasks.discard(task)
            self.pending_count -= 1


def main():
    # Do not log SDK request bodies, prompts, credentials, or Discord message content.
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    log.setLevel(logging.INFO)
    try:
        settings = Settings.load()
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    bot = RioClient(settings)
    bot.run(settings.discord_token, log_handler=None)


if __name__ == "__main__":
    main()
