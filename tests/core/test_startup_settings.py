import json
from pathlib import Path

import pytest

from rio_bot.core.config import Settings
from rio_bot.core.startup_settings import Conflict, Forbidden, StartupSettings
from rio_bot.core.store import Store


@pytest.fixture
def startup(tmp_path):
    base = Settings(api_key="local-test-only", discord_token="test", db_path=str(tmp_path / "rio.sqlite3"),
                    bot_admin_ids=frozenset({123}))
    Store(base.db_path, base.history_turns).close()
    return StartupSettings(base)


def test_startup_settings_load_while_new_store_remains_open(tmp_path):
    base = Settings(api_key="test-only", discord_token="test-only",
                    db_path=str(tmp_path / "rio.sqlite3"))
    store = Store(base.db_path, base.history_turns)
    try:
        # The real entrypoint keeps Store open while the startup loader opens a second connection.
        _, revision = StartupSettings(base).load()
        assert revision == "default"
        assert not store.db.in_transaction
    finally:
        store.close()


def test_saved_settings_apply_only_after_matching_ready(startup):
    saved = startup.save({"bare_call_text": "여기 있어.", "history_turns": 15}, None, "123")
    revision = saved["saved_revision"]
    assert startup.load()[0].history_turns == 12
    assert startup.begin(revision, "one")
    assert not startup.begin(revision, "one")
    assert startup.load()[0].bare_call_text == "여기 있어."
    assert startup.load(active_only=True)[0].bare_call_text != "여기 있어."
    startup.ready("unrelated")
    assert startup.status()["state"] == "applying"
    startup.ready(revision)
    assert startup.status()["state"] == "applied"
    assert startup.snapshot()["saved_revision"] is None
    assert startup.load()[0].history_turns == 15


def test_recovery_retains_saved_values_and_allows_retry(startup):
    saved = startup.save({"model": "new-model"}, None, "123")
    revision = saved["saved_revision"]
    with pytest.raises(Conflict):
        startup.save({"model": "conflicting-model"}, None, "123")
    startup.begin(revision, "first")
    assert startup.fail("first")
    assert not startup.fail("first")
    restored, active_revision = startup.load()
    assert restored.model == startup.base.model
    startup.ready(revision)
    assert startup.status()["state"] == "recovering"
    startup.ready(active_revision)
    assert startup.status()["state"] == "recovered"
    assert startup.snapshot()["saved_revision"] == revision
    assert startup.begin(revision, "retry")


def test_admin_and_secrets_are_validated_and_secrets_are_write_only(startup):
    with pytest.raises(Forbidden):
        startup.save({"bot_admin_ids": "123, 456"}, None, "456")
    with pytest.raises(ValueError, match="복구 관리자"):
        startup.save({"bot_admin_ids": "456"}, None, "123")
    with pytest.raises(ValueError, match="자격 증명"):
        startup.save({"provider": "gemini"}, None, "123")
    secret = "example-gemini-secret"
    result = startup.save(
        {"provider": "gemini", "model": "gemini-test"}, None, "123",
        credentials={"gemini": secret},
    )
    assert secret not in json.dumps(result)
    secret_files = list((Path(startup.base.db_path).parent / "startup-secrets").iterdir())
    assert len(secret_files) == 1
    assert secret_files[0].stat().st_mode & 0o777 == 0o600
    startup.begin(result["saved_revision"], "credentials")
    assert startup.load()[0].api_key == secret
    with startup.connection() as db:
        assert secret not in startup.row(db)["saved"]


def test_search_preview_uses_draft_without_saving_it(startup):
    draft = {"local_search_keywords": "테스트시설"}
    assert startup.preview("테스트시설 하나 알려 줘", draft)["route"] == "local"
    assert startup.snapshot()["saved_revision"] is None
    assert startup.preview("테스트시설 하나 알려 줘", {
        **draft, "local_search_enabled": False,
    })["route"] != "local"
