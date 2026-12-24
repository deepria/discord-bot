import os
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv

SUPPORTED_MODEL_PROVIDERS = frozenset({"openai", "gemini", "openrouter"})
GEMINI_THINKING_LEVELS = frozenset({"minimal", "low", "medium", "high"})
EXTERNAL_CONTEXT_POLICIES = frozenset({"full", "bot_interactions_only"})
MODEL_ROUTING_MODES = frozenset({"fixed", "adaptive"})
SEMANTIC_ROUTING_MODES = frozenset({"off", "shadow", "active"})
DEFAULT_BARE_CALL_TEXT = "응, 선생 듣고있어."
DEFAULT_OTHER_BOT_CALL_PREFIXES = ("히나야", "케이야", "호시노야", "키사키야")


def parse_call_prefixes(value: str, *, variable: str = "CALL_PREFIXES") -> tuple[str, ...]:
    """Parse a comma-separated, ordered set of message prefixes."""
    prefixes = tuple(dict.fromkeys(part.strip() for part in value.split(",") if part.strip()))
    if not prefixes or len(prefixes) > 20:
        raise ValueError(f"{variable}는 쉼표로 구분한 1~20개의 접두어여야 합니다.")
    if any(len(prefix) > 32 or any(char in prefix for char in "\r\n\0")
           for prefix in prefixes):
        raise ValueError("각 호출 접두어는 줄바꿈 없이 1~32자여야 합니다.")
    return prefixes


def parse_always_reply_channel_ids(value: str) -> tuple[int, ...]:
    parts = [part.strip() for part in value.split(",")] if value.strip() else []
    if any(not part.isascii() or not part.isdigit() or len(part) > 20 for part in parts):
        raise ValueError("ALWAYS_REPLY_CHANNEL_IDS에는 채널 ID를 쉼표로 구분해 입력해 주세요.")
    ids = tuple(sorted({int(part) for part in parts}))
    if len(ids) > 100 or any(not 0 < channel_id < 2**64 for channel_id in ids):
        raise ValueError("ALWAYS_REPLY_CHANNEL_IDS에는 유효한 채널 ID를 최대 100개 넣을 수 있어요.")
    return ids


def _provider(value: str, variable: str) -> str:
    provider = value.strip().lower()
    if provider not in SUPPORTED_MODEL_PROVIDERS:
        allowed = ", ".join(sorted(SUPPORTED_MODEL_PROVIDERS))
        raise ValueError(f"{variable}는 {allowed} 중 하나여야 합니다.")
    return provider


def parse_external_context_policy(value: str) -> str:
    policy = value.strip().lower()
    if policy not in EXTERNAL_CONTEXT_POLICIES:
        allowed = ", ".join(sorted(EXTERNAL_CONTEXT_POLICIES))
        raise ValueError(f"EXTERNAL_CONTEXT_POLICY는 {allowed} 중 하나여야 합니다.")
    return policy


def _env_key(provider: str) -> str:
    return {
        "openai": "OPENAI_API_KEY",
        "gemini": "GEMINI_API_KEY",
        "openrouter": "OPENROUTER_API_KEY",
    }[provider]


@dataclass(frozen=True)
class Settings:
    # api_key is retained for backwards-compatible direct construction in tests/scripts.
    # Runtime-loaded settings also keep provider-specific keys below.
    api_key: str
    discord_token: str
    model: str = "gpt-4.1-mini"
    memory_model: str = "gpt-4.1-mini"
    model_routing_mode: str = "fixed"
    model_routing_smart_threshold: float = 2.0
    semantic_routing_mode: str = "off"
    semantic_routing_model: str = ""
    model_routing_shadow: bool = False
    semantic_web_routing_shadow: bool = False
    structured_memory_shadow: bool = False
    memory_routing_smart_threshold: float = 2.0
    fast_model: str = "gpt-4.1-mini"
    smart_model: str = "gpt-4.1-mini"
    fast_output_tokens: int = 1000
    smart_output_tokens: int = 2000
    memory_output_tokens: int = 900
    provider: str = "openai"
    memory_provider: str = ""
    openai_api_key: str = ""
    gemini_api_key: str = ""
    gemini_tier1_api_key: str = ""
    gemini_tier1_model: str = ""
    openrouter_api_key: str = ""
    gemini_thinking_level: str = "low"
    gemini_total_output_tokens: int = 4096
    gemini_request_timeout_seconds: float = 8.0
    db_path: str = "data/rio.sqlite3"
    prompt_path: str = ""
    instruction_path: str = ""
    runtime_lore_path: str = ""
    context_path: str = ""
    call_prefixes: tuple[str, ...] = ("리오야",)
    dm_always_reply: bool = False
    public_memory_in_dm: bool = False
    external_context_policy: str = "bot_interactions_only"
    allowed_guild_ids: frozenset[int] = frozenset()
    cooldown: float = 5
    concurrency: int = 3
    output_tokens: int = 1000
    summary_every: int = 8
    history_turns: int = 12
    history_max_chars: int = 12000
    usage_log_path: str = "data/logs/usage.jsonl"
    event_log_path: str = "data/logs/events.jsonl"
    telemetry_db_path: str = ""
    channel_context_chars: int = 6000
    bot_admin_ids: frozenset[int] = frozenset()
    lore_path: str = ""
    lore_max_items: int = 6
    lore_max_chars: int = 3200
    community_lore: bool = True
    chat_web_search: bool = True
    runtime_timezone: str = "Asia/Seoul"
    runtime_locale: str = "ko-KR"
    runtime_default_location: str = ""
    vision_max_attachments: int = 4
    vision_max_emojis: int = 12
    vision_max_stickers: int = 8
    allow_user_mentions: bool = True
    shutdown_grace_seconds: float = 50.0
    always_reply_channel_ids: tuple[int, ...] = ()
    lore_tool_enabled: bool = False
    other_bot_call_prefixes: tuple[str, ...] = DEFAULT_OTHER_BOT_CALL_PREFIXES
    character_prompt: str | None = None
    ordinary_relationship_prompt: str | None = None
    admin_relationship_prompt: str | None = None
    bare_call_text: str = DEFAULT_BARE_CALL_TEXT
    automated_bare_call_text: str = "응, 듣고 있어."
    empty_reply_text: str = "응, 선생님."
    error_reply_text: str = "지금은 답변을 이어가기 어렵네요. 잠시 후 다시 불러 주세요."
    input_limit_reply_text: str = "한 번에 {limit}자 이내로 이야기해 주세요."
    memory_reset_reply_text: str = "기억이 갱신됐어요. 다시 말해 주세요."
    pending_limit: int = 100
    input_limit: int = 4000
    chunk_limit: int = 1900
    reply_to_rio: bool = False
    reply_to_external_bots: bool = True
    auto_reply_skip_other: bool = True
    live_info_keywords: tuple[str, ...] = ()
    local_search_keywords: tuple[str, ...] = ()
    lore_search_keywords: tuple[str, ...] = ()
    live_search_enabled: bool = True
    local_search_enabled: bool = True
    lore_search_enabled: bool = True
    search_route_priority: str = "local_first"

    def api_key_for(self, provider: str) -> str:
        provider = _provider(provider, "provider")
        explicit = {
            "openai": self.openai_api_key,
            "gemini": self.gemini_api_key,
            "openrouter": self.openrouter_api_key,
        }[provider].strip()
        if explicit:
            return explicit
        # Legacy Settings("key", "token") means an OpenAI configuration. For manually
        # constructed non-OpenAI settings, api_key is the selected primary provider key.
        if provider == self.provider or (provider == "openai" and self.provider == "openai"):
            return self.api_key.strip()
        return ""

    @classmethod
    def load(cls):
        load_dotenv(Path.cwd() / ".env.local", override=False)
        load_dotenv(Path.cwd() / ".env", override=False)

        token = os.getenv("DISCORD_TOKEN", "").strip()
        if not token:
            raise ValueError(".env.local에 DISCORD_TOKEN을 설정해 주세요.")

        provider = _provider(os.getenv("LLM_PROVIDER", "openai"), "LLM_PROVIDER")
        memory_provider = _provider(
            os.getenv("MEMORY_PROVIDER", "").strip() or provider, "MEMORY_PROVIDER")

        # OPENAI_MODEL remains a backwards-compatible alias for existing deployments.
        model = (os.getenv("LLM_MODEL", "").strip()
                 or os.getenv("OPENAI_MODEL", "").strip()
                 or ("gpt-4.1-mini" if provider == "openai" else ""))
        if not model:
            raise ValueError("LLM_MODEL을 설정해 주세요.")

        model_routing_mode = os.getenv("MODEL_ROUTING_MODE", "fixed").strip().lower()
        if model_routing_mode not in MODEL_ROUTING_MODES:
            allowed = ", ".join(sorted(MODEL_ROUTING_MODES))
            raise ValueError(f"MODEL_ROUTING_MODE은 {allowed} 중 하나여야 합니다.")
        try:
            model_routing_smart_threshold = float(
                os.getenv("MODEL_ROUTING_SMART_THRESHOLD", "2.0")
            )
        except ValueError as exc:
            raise ValueError("MODEL_ROUTING_SMART_THRESHOLD는 숫자여야 합니다.") from exc
        if not 0.1 <= model_routing_smart_threshold <= 10.0:
            raise ValueError("MODEL_ROUTING_SMART_THRESHOLD는 0.1~10.0 사이여야 합니다.")
        semantic_routing_mode = os.getenv("SEMANTIC_ROUTING_MODE", "off").strip().lower()
        if semantic_routing_mode not in SEMANTIC_ROUTING_MODES:
            allowed = ", ".join(sorted(SEMANTIC_ROUTING_MODES))
            raise ValueError(f"SEMANTIC_ROUTING_MODE은 {allowed} 중 하나여야 합니다.")
        model_routing_shadow = os.getenv("MODEL_ROUTING_SHADOW", "false").strip().lower()
        semantic_web_routing_shadow = os.getenv(
            "SEMANTIC_WEB_ROUTING_SHADOW", "false"
        ).strip().lower()
        if model_routing_shadow not in {"true", "false"}:
            raise ValueError("MODEL_ROUTING_SHADOW는 true 또는 false여야 합니다.")
        if semantic_web_routing_shadow not in {"true", "false"}:
            raise ValueError("SEMANTIC_WEB_ROUTING_SHADOW는 true 또는 false여야 합니다.")
        structured_memory_shadow = os.getenv("STRUCTURED_MEMORY_SHADOW", "false").strip().lower()
        if structured_memory_shadow not in {"true", "false"}:
            raise ValueError("STRUCTURED_MEMORY_SHADOW는 true 또는 false여야 합니다.")

        fast_model = os.getenv("LLM_FAST_MODEL", "").strip() or model
        smart_model = os.getenv("LLM_SMART_MODEL", "").strip() or model
        semantic_routing_model = os.getenv("SEMANTIC_ROUTING_MODEL", "").strip() or fast_model
        if any(len(value) > 200 or any(c in value for c in "\r\n\0")
               for value in (fast_model, smart_model, semantic_routing_model)):
            raise ValueError(
                "LLM_FAST_MODEL, LLM_SMART_MODEL, SEMANTIC_ROUTING_MODEL은 줄바꿈 없이 200자 이하여야 합니다.")

        memory_model_env = os.getenv("MEMORY_MODEL", "").strip()
        if memory_provider != provider and not memory_model_env:
            raise ValueError("MEMORY_PROVIDER가 다르면 MEMORY_MODEL도 설정해 주세요.")
        memory_model = memory_model_env or model

        keys = {
            "openai": os.getenv("OPENAI_API_KEY", "").strip(),
            "gemini": os.getenv("GEMINI_API_KEY", "").strip(),
            "openrouter": os.getenv("OPENROUTER_API_KEY", "").strip(),
        }
        gemini_tier1_api_key = os.getenv("GEMINI_TIER1_API_KEY", "").strip()
        gemini_tier1_model = os.getenv("GEMINI_TIER1_MODEL", "").strip()
        if bool(gemini_tier1_api_key) != bool(gemini_tier1_model):
            raise ValueError("GEMINI_TIER1_API_KEY와 GEMINI_TIER1_MODEL은 함께 설정해야 합니다.")
        for selected in {provider, memory_provider}:
            if not keys[selected]:
                raise ValueError(f"{_env_key(selected)}를 설정해 주세요.")

        output_tokens = int(os.getenv("MAX_OUTPUT_TOKENS", "1000"))
        fast_output_tokens = int(os.getenv("FAST_MAX_OUTPUT_TOKENS", str(output_tokens)))
        smart_output_tokens = int(os.getenv("SMART_MAX_OUTPUT_TOKENS", str(max(output_tokens, 2000))))
        memory_output_tokens = int(os.getenv("MEMORY_MAX_OUTPUT_TOKENS", "900"))
        try:
            memory_routing_smart_threshold = float(
                os.getenv("MEMORY_ROUTING_SMART_THRESHOLD", str(model_routing_smart_threshold))
            )
        except ValueError as exc:
            raise ValueError("MEMORY_ROUTING_SMART_THRESHOLD는 숫자여야 합니다.") from exc
        if not 0.1 <= memory_routing_smart_threshold <= 10.0:
            raise ValueError("MEMORY_ROUTING_SMART_THRESHOLD는 0.1~10.0 사이여야 합니다.")
        gemini_thinking_level = os.getenv("GEMINI_THINKING_LEVEL", "low").strip().lower()
        if gemini_thinking_level not in GEMINI_THINKING_LEVELS:
            allowed = ", ".join(sorted(GEMINI_THINKING_LEVELS))
            raise ValueError(f"GEMINI_THINKING_LEVEL은 {allowed} 중 하나여야 합니다.")
        gemini_total_output_tokens = int(os.getenv(
            "GEMINI_TOTAL_OUTPUT_TOKENS", str(max(4096, output_tokens))))
        try:
            gemini_request_timeout_seconds = float(
                os.getenv("GEMINI_REQUEST_TIMEOUT_SECONDS", "8")
            )
        except ValueError as exc:
            raise ValueError("GEMINI_REQUEST_TIMEOUT_SECONDS는 숫자여야 합니다.") from exc

        dm = os.getenv("DM_ALWAYS_REPLY", "false").lower()
        if dm not in {"true", "false"}:
            raise ValueError("DM_ALWAYS_REPLY는 true 또는 false여야 합니다.")
        public_memory = os.getenv("PUBLIC_SERVER_MEMORY_IN_DM", "false").lower()
        if public_memory not in {"true", "false"}:
            raise ValueError("PUBLIC_SERVER_MEMORY_IN_DM은 true 또는 false여야 합니다.")
        external_context_policy = parse_external_context_policy(
            os.getenv("EXTERNAL_CONTEXT_POLICY", "bot_interactions_only")
        )
        community_lore = os.getenv("COMMUNITY_LORE", "true").lower()
        if community_lore not in {"true", "false"}:
            raise ValueError("COMMUNITY_LORE는 true 또는 false여야 합니다.")
        lore_tool = os.getenv("LORE_TOOL_ENABLED", "false").strip().lower()
        if lore_tool not in {"true", "false"}:
            raise ValueError("LORE_TOOL_ENABLED는 true 또는 false여야 합니다.")
        chat_web_search = os.getenv("CHAT_WEB_SEARCH", "true").lower()
        if chat_web_search not in {"true", "false"}:
            raise ValueError("CHAT_WEB_SEARCH는 true 또는 false여야 합니다.")
        allow_user_mentions = os.getenv("ALLOW_USER_MENTIONS", "true").lower()
        if allow_user_mentions not in {"true", "false"}:
            raise ValueError("ALLOW_USER_MENTIONS는 true 또는 false여야 합니다.")

        runtime_timezone = os.getenv("RUNTIME_TIMEZONE", "Asia/Seoul").strip() or "Asia/Seoul"
        try:
            ZoneInfo(runtime_timezone)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"알 수 없는 RUNTIME_TIMEZONE입니다: {runtime_timezone}") from exc
        runtime_locale = os.getenv("RUNTIME_LOCALE", "ko-KR").strip() or "ko-KR"
        runtime_default_location = os.getenv("RUNTIME_DEFAULT_LOCATION", "").strip()
        if (len(runtime_locale) > 32 or any(c in runtime_locale for c in "\r\n\0")
                or len(runtime_default_location) > 100
                or any(c in runtime_default_location for c in "\r\n\0")):
            raise ValueError("RUNTIME_LOCALE은 32자, RUNTIME_DEFAULT_LOCATION은 100자 이하여야 합니다.")

        vision_max_attachments = int(os.getenv("VISION_MAX_ATTACHMENTS", "4"))
        vision_max_emojis = int(os.getenv("VISION_MAX_EMOJIS", "12"))
        vision_max_stickers = int(os.getenv("VISION_MAX_STICKERS", "8"))
        try:
            shutdown_grace_seconds = float(os.getenv("SHUTDOWN_GRACE_SECONDS", "50"))
        except ValueError as exc:
            raise ValueError("SHUTDOWN_GRACE_SECONDS는 숫자여야 합니다.") from exc

        s = cls(
            api_key=keys[provider], discord_token=token,
            provider=provider, memory_provider=memory_provider,
            openai_api_key=keys["openai"], gemini_api_key=keys["gemini"],
            gemini_tier1_api_key=gemini_tier1_api_key, gemini_tier1_model=gemini_tier1_model,
            openrouter_api_key=keys["openrouter"],
            gemini_thinking_level=gemini_thinking_level,
            gemini_total_output_tokens=gemini_total_output_tokens,
            gemini_request_timeout_seconds=gemini_request_timeout_seconds,
            bot_admin_ids=frozenset(int(x.strip()) for x in
                                   os.getenv("BOT_ADMIN_IDS", "").split(",") if x.strip()),
            model=model,
            memory_model=memory_model,
            model_routing_mode=model_routing_mode,
            model_routing_smart_threshold=model_routing_smart_threshold,
            semantic_routing_mode=semantic_routing_mode,
            semantic_routing_model=semantic_routing_model,
            model_routing_shadow=model_routing_shadow == "true",
            semantic_web_routing_shadow=semantic_web_routing_shadow == "true",
            structured_memory_shadow=structured_memory_shadow == "true",
            memory_routing_smart_threshold=memory_routing_smart_threshold,
            fast_model=fast_model,
            smart_model=smart_model,
            fast_output_tokens=fast_output_tokens,
            smart_output_tokens=smart_output_tokens,
            memory_output_tokens=memory_output_tokens,
            db_path=os.getenv("DATABASE_PATH", "data/rio.sqlite3"),
            prompt_path=os.getenv("CHARACTER_PROMPT_PATH", ""),
            instruction_path=os.getenv("INSTRUCTION_PATH", "data/instructions.json"),
            runtime_lore_path=os.getenv("RUNTIME_LORE_PATH", "data/runtime_lore.json"),
            context_path=os.getenv("CONTEXT_PATH", "data/contexts.json"),
            call_prefixes=parse_call_prefixes(os.getenv("CALL_PREFIXES", "리오야")),
            other_bot_call_prefixes=parse_call_prefixes(
                os.getenv("OTHER_BOT_CALL_PREFIXES", ",".join(DEFAULT_OTHER_BOT_CALL_PREFIXES)),
                variable="OTHER_BOT_CALL_PREFIXES",
            ),
            dm_always_reply=dm == "true",
            always_reply_channel_ids=parse_always_reply_channel_ids(
                os.getenv("ALWAYS_REPLY_CHANNEL_IDS", "")
            ),
            public_memory_in_dm=public_memory == "true",
            external_context_policy=external_context_policy,
            allowed_guild_ids=frozenset(int(x.strip()) for x in
                                       os.getenv("ALLOWED_GUILD_IDS", "").split(",") if x.strip()),
            cooldown=float(os.getenv("COOLDOWN_SECONDS", "5")),
            concurrency=int(os.getenv("MAX_CONCURRENT_REQUESTS", "3")),
            output_tokens=output_tokens,
            summary_every=int(os.getenv("SUMMARY_EVERY", "8")),
            channel_context_chars=int(os.getenv("CHANNEL_CONTEXT_CHARS", "6000")),
            history_turns=int(os.getenv("HISTORY_TURNS", "12")),
            history_max_chars=int(os.getenv("HISTORY_MAX_CHARS", "12000")),
            usage_log_path=os.getenv("USAGE_LOG_PATH", "data/logs/usage.jsonl"),
            event_log_path=os.getenv("EVENT_LOG_PATH", "data/logs/events.jsonl"),
            telemetry_db_path=os.getenv("TELEMETRY_DB_PATH", str(
                Path(os.getenv("DATABASE_PATH", "data/rio.sqlite3")).parent / "telemetry.sqlite3")),
            lore_path=os.getenv("LORE_PATH", ""),
            lore_max_items=int(os.getenv("LORE_MAX_ITEMS", "6")),
            lore_max_chars=int(os.getenv("LORE_MAX_CHARS", "3200")),
            community_lore=community_lore == "true",
            lore_tool_enabled=lore_tool == "true",
            chat_web_search=chat_web_search == "true",
            allow_user_mentions=allow_user_mentions == "true",
            runtime_timezone=runtime_timezone,
            runtime_locale=runtime_locale,
            runtime_default_location=runtime_default_location,
            vision_max_attachments=vision_max_attachments,
            vision_max_emojis=vision_max_emojis,
            vision_max_stickers=vision_max_stickers,
            shutdown_grace_seconds=shutdown_grace_seconds,
        )
        vision_total = s.vision_max_attachments + s.vision_max_emojis + s.vision_max_stickers
        if not (0 <= s.cooldown <= 3600 and 1 <= s.concurrency <= 20
                and 128 <= s.output_tokens <= 4096
                and 128 <= s.fast_output_tokens <= 65536
                and 128 <= s.smart_output_tokens <= 65536
                and 128 <= s.memory_output_tokens <= 65536
                and s.output_tokens <= s.gemini_total_output_tokens <= 65536
                and 3 <= s.gemini_request_timeout_seconds <= 60
                and 0 <= s.history_max_chars <= 120000
                and 0 <= s.channel_context_chars <= 12000
                and 2 <= s.summary_every <= s.history_turns <= 30
                and 0 <= s.lore_max_items <= 20 and 0 <= s.lore_max_chars <= 12000
                and 0 <= s.vision_max_attachments <= 32
                and 0 <= s.vision_max_emojis <= 32
                and 0 <= s.vision_max_stickers <= 32
                and vision_total <= 32
                and 0 <= s.shutdown_grace_seconds <= 55):
            raise ValueError("설정 범위 오류: cooldown 0~3600, concurrency 1~20, "
                             "output_tokens 128~4096, Gemini total output은 output_tokens~65536, "
                             "Gemini request timeout은 3~60초, "
                             "2 <= summary_every <= history_turns <= 30, "
                             "lore_max_items 0~20, lore_max_chars 0~12000, "
                             "vision source quota는 각각 0~32이고 합계는 32 이하, "
                             "shutdown grace는 0~55초")
        return s
