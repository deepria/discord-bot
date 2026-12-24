"""Settings revisions shared by the Discord process and its control agent."""

import json
import os
import sqlite3
import sys
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from importlib.resources import files
from pathlib import Path
from time import time
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .config import (
    MODEL_ROUTING_MODES,
    SUPPORTED_MODEL_PROVIDERS,
    Settings,
    parse_always_reply_channel_ids,
)

APPLY_TIMEOUT = 180


@dataclass(frozen=True)
class Field:
    label: str
    kind: str = "text"
    minimum: int | None = None
    maximum: int | None = None
    options: tuple[str, ...] = ()


PROVIDER = tuple(sorted(SUPPORTED_MODEL_PROVIDERS))
FIELDS = {
    "캐릭터와 응답": {
        "character_prompt": Field("기본 캐릭터 프롬프트", "multiline", maximum=16000),
        "ordinary_relationship_prompt": Field("일반 관계와 호칭", "multiline", maximum=6000),
        "admin_relationship_prompt": Field("관리자 관계와 호칭", "multiline", maximum=6000),
        "bare_call_text": Field("이름만 불렀을 때", maximum=500),
        "automated_bare_call_text": Field("다른 봇이 이름만 불렀을 때", maximum=500),
        "empty_reply_text": Field("답변이 비어 있을 때", maximum=500),
        "error_reply_text": Field("답변에 실패했을 때", maximum=500),
        "input_limit_reply_text": Field("입력 길이를 초과했을 때 ({limit}는 입력 한도)", maximum=500),
        "memory_reset_reply_text": Field("기억이 갱신됐을 때", maximum=500),
    },
    "모델과 시간": {
        "provider": Field("답변 제공자", options=PROVIDER),
        "model": Field("답변 모델", maximum=200),
        "memory_provider": Field("기억 제공자", options=PROVIDER),
        "memory_model": Field("기억 모델", maximum=200),
        "model_routing_mode": Field("모델 라우팅 모드", options=tuple(sorted(MODEL_ROUTING_MODES))),
        "fast_model": Field("빠른 모델", maximum=200),
        "smart_model": Field("정밀 모델", maximum=200),
        "fast_output_tokens": Field("빠른 모델 출력 한도", "int", 128, 65536),
        "smart_output_tokens": Field("정밀 모델 출력 한도", "int", 128, 65536),
        "memory_output_tokens": Field("기억 모델 출력 한도", "int", 128, 65536),
        "model_routing_smart_threshold": Field("정밀 모델 전환 점수", "number", 0.1, 10),
        "memory_routing_smart_threshold": Field("기억 모델 전환 점수", "number", 0.1, 10),
        "runtime_timezone": Field("시간대 (예: Asia/Seoul)", maximum=100),
    },
    "접근과 처리 한도": {
        "bot_admin_ids": Field("봇 관리자 ID", "ids"),
        "allowed_guild_ids": Field("허용 서버 ID", "ids"),
        "history_turns": Field("기억에 포함할 대화 턴", "int", 2, 30),
        "summary_every": Field("요약 주기 (턴)", "int", 2, 30),
        "concurrency": Field("동시 응답 수", "int", 1, 20),
        "pending_limit": Field("대기 요청 상한", "int", 1, 1000),
        "input_limit": Field("최대 입력 글자 수", "int", 1, 40000),
        "chunk_limit": Field("답변 분할 길이 (UTF-16 단위)", "int", 100, 2000),
    },
    "호출과 검색 조건": {
        "reply_to_rio": Field("멘션 없는 리오 답글에도 응답", "bool"),
        "reply_to_external_bots": Field("다른 봇의 직접 호출에 응답", "bool"),
        "auto_reply_skip_other": Field("다른 대상에게 보낸 메시지 건너뛰기", "bool"),
        "live_info_keywords": Field("최신 정보로 분류할 추가 표현", "keywords"),
        "local_search_keywords": Field("장소 검색으로 분류할 추가 표현", "keywords"),
        "lore_search_keywords": Field("세계관 조회로 분류할 추가 표현", "keywords"),
        "search_route_priority": Field("장소·세계관 조건이 겹칠 때", options=("local_first", "lore_first")),
        "live_search_enabled": Field("최신 정보 검색 경로", "bool"),
        "local_search_enabled": Field("장소 검색 경로", "bool"),
        "lore_search_enabled": Field("세계관 검색 경로", "bool"),
    },
}
SPECS = {key: field for group in FIELDS.values() for key, field in group.items()}


KEY_REFERENCE = "_provider_key_references"


class Conflict(ValueError):
    pass


class Forbidden(ValueError):
    pass


def default_value(base, key):
    if key == "character_prompt" and base.prompt_path:
        return Path(base.prompt_path).read_text(encoding="utf-8")
    prompts = {
        "character_prompt": "rio.md",
        "ordinary_relationship_prompt": "ordinary_relationship.md",
        "admin_relationship_prompt": "special_dm.md",
    }
    if key in prompts:
        return files("rio_bot").joinpath("prompts", prompts[key]).read_text(encoding="utf-8")
    if key == "memory_provider":
        return base.memory_provider or base.provider
    value = getattr(base, key)
    if isinstance(value, frozenset):
        return ", ".join(map(str, sorted(value)))
    if isinstance(value, tuple):
        return ", ".join(value)
    return value


def parse_value(key, raw):
    field = SPECS.get(key)
    if field is None:
        raise ValueError("알 수 없는 시작 설정입니다.")
    if isinstance(raw, str):
        raw = raw.replace("\r\n", "\n").strip()
    if field.kind == "bool":
        if type(raw) is bool:
            return raw
    elif field.kind in {"int", "number"}:
        if (type(raw) is int or (field.kind == "number" and type(raw) is float)) and (
            field.minimum <= raw <= field.maximum
        ):
            return raw
    elif isinstance(raw, str) and "\0" not in raw and (
        field.kind == "multiline" or not any(ch in raw for ch in "\r\n")
    ):
        if field.kind == "ids":
            return ", ".join(map(str, parse_always_reply_channel_ids(raw)))
        if field.kind == "keywords":
            parts = tuple(dict.fromkeys(part.strip() for part in raw.split(",") if part.strip()))
            if len(parts) <= 30 and all(len(part) <= 60 for part in parts):
                return ", ".join(parts)
        elif raw and (not field.options or raw in field.options) and (
            field.maximum is None or len(raw) <= field.maximum
        ):
            return raw
    raise ValueError(f"{field.label}의 입력값을 확인해 주세요.")


def retire_keys(base, references):
    for reference in references:
        try:
            secret_path(base, reference).unlink(missing_ok=True)
        except OSError:
            pass


def secret_path(base, reference):
    if not isinstance(reference, str) or UUID(reference).hex != reference:
        raise ValueError("제공자 자격 증명 참조가 올바르지 않습니다.")
    return Path(base.db_path).resolve().parent / "startup-secrets" / reference


def write_provider_key(base, raw):
    if not isinstance(raw, str) or not 8 <= len(raw) <= 1024 or any(ch.isspace() for ch in raw):
        raise ValueError("유효한 제공자 키를 입력해 주세요.")
    reference = uuid4().hex
    path = secret_path(base, reference)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    if path.parent.is_symlink() or path.parent.stat().st_mode & 0o077:
        raise ValueError("제공자 키 저장소 권한을 확인해 주세요.")
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as handle:
        handle.write(raw)
        handle.flush()
        os.fsync(handle.fileno())
    return reference


def configured_key(base, provider):
    return getattr(base, f"{provider}_api_key") or (base.api_key if provider == base.provider else "")


def effective_settings(base, overrides):
    values = {key: parse_value(key, value) for key, value in overrides.items() if key != KEY_REFERENCE}
    references = overrides.get(KEY_REFERENCE, {})
    if references.keys() - SUPPORTED_MODEL_PROVIDERS:
        raise ValueError("지원하지 않는 제공자입니다.")
    keys = {provider: configured_key(base, provider) for provider in SUPPORTED_MODEL_PROVIDERS}
    for provider, reference in references.items():
        path = secret_path(base, reference)
        try:
            keys[provider] = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ValueError("제공자 자격 증명을 읽을 수 없습니다.") from exc
    for key, value in tuple(values.items()):
        if SPECS[key].kind == "ids":
            values[key] = frozenset(parse_always_reply_channel_ids(value))
        elif SPECS[key].kind == "keywords":
            values[key] = tuple(part.strip() for part in value.split(",") if part.strip())
    settings = replace(base, **values)
    if settings.summary_every > settings.history_turns:
        raise ValueError("요약 주기는 기억에 포함할 대화 턴보다 클 수 없습니다.")
    if not base.bot_admin_ids.issubset(settings.bot_admin_ids):
        raise ValueError("배포에서 지정한 복구 관리자 ID는 유지해야 합니다.")
    try:
        ZoneInfo(settings.runtime_timezone)
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise ValueError("올바른 IANA 시간대를 입력해 주세요.") from exc
    for provider in {settings.provider, settings.memory_provider or settings.provider}:
        if not keys[provider]:
            raise ValueError(f"{provider} 제공자의 자격 증명이 설정되어 있지 않습니다.")
    return replace(
        settings, api_key=keys[settings.provider],
        **{f"{provider}_api_key": key for provider, key in keys.items()},
    )


class StartupSettings:
    def __init__(self, base):
        self.base = base

    @contextmanager
    def connection(self):
        uri = Path(self.base.db_path).resolve().as_uri() + "?mode=rw"
        with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("""
                CREATE TABLE IF NOT EXISTS startup_settings (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    applied_revision TEXT NOT NULL DEFAULT 'default',
                    applied TEXT NOT NULL DEFAULT '{}',
                    saved_revision TEXT,
                    saved TEXT,
                    request_id TEXT,
                    target_revision TEXT,
                    state TEXT,
                    deadline REAL
                )""")
            db.execute("""
                CREATE TABLE IF NOT EXISTS startup_apply_requests (
                    request_id TEXT PRIMARY KEY, revision TEXT NOT NULL
                )
            """)
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT OR IGNORE INTO startup_settings(id) VALUES (1)")
            yield db

    @staticmethod
    def row(db):
        return db.execute("SELECT * FROM startup_settings WHERE id=1").fetchone()

    @staticmethod
    def operation(row):
        if not row["request_id"]:
            return None
        return {
            "request_id": row["request_id"],
            "revision": row["target_revision"],
            "state": row["state"],
            "deadline": row["deadline"],
        }

    def preview(self, text, changes):
        from rio_bot.ai.information_pipeline import InformationPipeline

        if not isinstance(text, str) or not 1 <= len(text.strip()) <= 2000:
            raise ValueError("테스트 메시지를 1~2000자로 입력해 주세요.")
        with self.connection() as db:
            row = self.row(db)
        saved = json.loads(row["saved"] if row["saved"] is not None else row["applied"])
        for key, value in changes.items():
            if key not in FIELDS["호출과 검색 조건"]:
                continue
            if value is None:
                saved.pop(key, None)
            else:
                saved[key] = value
        pipeline = object.__new__(InformationPipeline)
        from .runtime_settings_snapshot import runtime_settings_snapshot

        effective = effective_settings(self.base, saved)
        search_enabled = next(row["value"] for row in runtime_settings_snapshot(effective)
                              if row["key"] == "chat_web_search")
        pipeline.settings = replace(effective, chat_web_search=search_enabled)
        if pipeline.is_local_request(text):
            return {"route": "local", "search": "auto" if pipeline.settings.chat_web_search else "none"}
        route, _, _, web_mode = pipeline.classify_search_route(text)
        return {"route": route, "search": web_mode}

    def catalog(self, actor_id):
        uri = Path(self.base.db_path).resolve().as_uri() + "?mode=ro"
        try:
            with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db:
                row = db.execute(
                    "SELECT measured_at,catalog FROM console_settings_catalog WHERE actor_id=?",
                    (actor_id,),
                ).fetchone()
        except sqlite3.OperationalError:
            row = None
        return json.loads(row[1]) if row and time() - row[0] < 180 else []

    def admin_ids(self):
        uri = Path(self.base.db_path).resolve().as_uri() + "?mode=ro"
        try:
            with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db:
                row = db.execute("SELECT applied FROM startup_settings WHERE id=1").fetchone()
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc):
                raise
            row = None
        override = json.loads(row[0]).get("bot_admin_ids") if row else None
        if override is None:
            return self.base.bot_admin_ids
        return frozenset(parse_always_reply_channel_ids(override)) | self.base.bot_admin_ids

    def status(self):
        with self.connection() as db:
            return self.operation(self.row(db))

    def snapshot(self, actor=None):
        with self.connection() as db:
            row = self.row(db)
        applied = json.loads(row["applied"])
        saved = json.loads(row["saved"]) if row["saved"] is not None else applied
        return {
            "can_manage_sensitive": actor is not None and int(actor) in self.base.bot_admin_ids,
            "applied_revision": row["applied_revision"],
            "saved_revision": row["saved_revision"],
            "operation": self.operation(row),
            "credentials": [
                {"provider": provider,
                 "current": bool(applied.get(KEY_REFERENCE, {}).get(provider) or configured_key(self.base, provider)),
                 "saved": bool(saved.get(KEY_REFERENCE, {}).get(provider) or configured_key(self.base, provider)),
                 "changed": applied.get(KEY_REFERENCE, {}).get(provider) != saved.get(KEY_REFERENCE, {}).get(provider)}
                for provider in PROVIDER
            ],
            "groups": [
                {"name": name, "fields": [
                    {"key": key, **vars(field), "default": default_value(self.base, key),
                     "current": applied.get(key, default_value(self.base, key)),
                     "saved": saved.get(key, default_value(self.base, key))}
                    for key, field in fields.items()
                ]}
                for name, fields in FIELDS.items()
            ],
        }

    def save(self, changes, expected, actor, *, discard=False, credentials=None):
        if not isinstance(changes, dict):
            raise TypeError("변경할 설정을 입력해 주세요.")
        credentials = credentials or {}
        if credentials.keys() - SUPPORTED_MODEL_PROVIDERS:
            raise ValueError("지원하지 않는 제공자입니다.")
        retire = set()
        with self.connection() as db:
            row = self.row(db)
            if row["state"] in {"applying", "recovering"} or expected != row["saved_revision"]:
                raise Conflict("설정이 이미 변경됐습니다. 새로 읽은 뒤 다시 시도해 주세요.")
            current = json.loads(row["applied"])
            previous_saved = json.loads(row["saved"]) if row["saved"] is not None else current
            values = previous_saved.copy()
            if ("bot_admin_ids" in changes or credentials) and int(actor) not in self.base.bot_admin_ids:
                raise Forbidden("배포에서 지정한 관리자만 봇 관리자 ID와 제공자 키를 편집할 수 있습니다.")
            if discard:
                if int(actor) not in self.base.bot_admin_ids and (
                    values.get("bot_admin_ids") != current.get("bot_admin_ids")
                    or values.get(KEY_REFERENCE) != current.get(KEY_REFERENCE)
                ):
                    raise Forbidden("배포에서 지정한 관리자만 이 변경을 취소할 수 있습니다.")
                values = current.copy()
            for key, raw in changes.items():
                if key not in SPECS:
                    raise ValueError("알 수 없는 시작 설정입니다.")
                if raw is None:
                    values.pop(key, None)
                else:
                    values[key] = parse_value(key, raw)
            new_paths = []
            try:
                references = values.get(KEY_REFERENCE, {}).copy()
                for provider, raw in credentials.items():
                    if raw is None:
                        references.pop(provider, None)
                    else:
                        reference = write_provider_key(self.base, raw)
                        new_paths.append(secret_path(self.base, reference))
                        references[provider] = reference
                if references:
                    values[KEY_REFERENCE] = references
                else:
                    values.pop(KEY_REFERENCE, None)
                effective_settings(self.base, values)
            except (OSError, ValueError):
                retire_keys(self.base, (path.name for path in new_paths))
                raise
            if values != previous_saved:
                db.execute("UPDATE startup_settings SET saved_revision=?, saved=? WHERE id=1", (
                    uuid4().hex if values != current else None,
                    json.dumps(values, ensure_ascii=False) if values != current else None,
                ))
                retire = set(previous_saved.get(KEY_REFERENCE, {}).values()) - (
                    set(current.get(KEY_REFERENCE, {}).values()) | set(references.values())
                )
        retire_keys(self.base, retire)
        return self.snapshot(actor)

    def begin(self, revision, request_id):
        with self.connection() as db:
            row = self.row(db)
            prior = db.execute(
                "SELECT revision FROM startup_apply_requests WHERE request_id=?", (request_id,)
            ).fetchone()
            if prior is not None or request_id == row["request_id"]:
                if revision != (prior["revision"] if prior else row["target_revision"]):
                    raise Conflict("같은 요청 ID를 다른 설정에 사용할 수 없습니다.")
                return False
            if row["state"] in {"applying", "recovering"} or not revision or revision != row["saved_revision"]:
                raise Conflict("이 설정을 적용할 수 없습니다. 변경사항을 다시 불러와 주세요.")
            effective_settings(self.base, json.loads(row["saved"]))
            db.execute("INSERT INTO startup_apply_requests VALUES (?, ?)", (request_id, revision))
            db.execute(
                "UPDATE startup_settings SET request_id=?, target_revision=?, state='applying', deadline=? WHERE id=1",
                (request_id, revision, time() + APPLY_TIMEOUT),
            )
        return True

    def load(self, *, active_only=False):
        with self.connection() as db:
            row = self.row(db)
        applying = (not active_only and row["state"] == "applying" and row["deadline"] > time())
        revision = row["target_revision"] if applying else row["applied_revision"]
        document = row["saved"] if applying else row["applied"]
        return effective_settings(self.base, json.loads(document)), revision

    def ready(self, revision):
        with self.connection() as db:
            row = self.row(db)
            if row["state"] == "recovering" and row["applied_revision"] == revision:
                db.execute("UPDATE startup_settings SET state='recovered' WHERE id=1")
            if row["state"] != "applying" or row["target_revision"] != revision:
                return
            retire = set(json.loads(row["applied"]).get(KEY_REFERENCE, {}).values()) - set(
                json.loads(row["saved"]).get(KEY_REFERENCE, {}).values()
            )
            db.execute("""
                UPDATE startup_settings SET applied_revision=target_revision, applied=saved,
                    saved_revision=NULL, saved=NULL, state='applied' WHERE id=1
                """)
        retire_keys(self.base, retire)

    def fail(self, request_id):
        with self.connection() as db:
            changed = db.execute("""
                UPDATE startup_settings SET state='recovering', deadline=?
                WHERE id=1 AND state='applying' AND request_id=?
                """, (time() + APPLY_TIMEOUT, request_id)).rowcount
        return bool(changed)

    def recovery_failed(self, request_id):
        with self.connection() as db:
            db.execute("""
                UPDATE startup_settings SET state='recovery_failed'
                WHERE id=1 AND state='recovering' AND request_id=?
                """, (request_id,))


def control_main():
    request = json.load(sys.stdin)
    store = StartupSettings(Settings.load())
    try:
        action = request["action"]
        if action == "save":
            result = store.save(
                request["changes"], request["expected"], request["actor_id"],
                discard=request.get("discard", False), credentials=request.get("credentials"),
            )
        elif action == "begin":
            started = store.begin(request["revision"], request["request_id"])
            result = {"started": started, "snapshot": store.snapshot(request.get("actor_id"))}
        elif action == "fail":
            result = {"recover": store.fail(request["request_id"])}
        elif action == "recovery_failed":
            store.recovery_failed(request["request_id"])
            result = {}
        elif action == "status":
            result = {"operation": store.status()}
        elif action == "snapshot":
            result = store.snapshot(request.get("actor_id"))
        elif action == "preview":
            result = store.preview(request["text"], request["changes"])
        elif action == "catalog":
            result = {"guilds": store.catalog(request["actor_id"])}
        elif action == "admin_ids":
            result = {"ids": [str(item) for item in store.admin_ids()]}
        else:
            raise ValueError("지원하지 않는 설정 작업입니다.")
        print(json.dumps({"result": result}, ensure_ascii=False))
    except (TypeError, ValueError) as exc:
        code = 409 if isinstance(exc, Conflict) else 403 if isinstance(exc, Forbidden) else 422
        print(json.dumps({"status_code": code, "detail": str(exc)}, ensure_ascii=False))
