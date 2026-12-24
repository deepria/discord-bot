"""Console access to the same runtime content used by the Discord commands."""

import json
import sys

from .admin_db import AdminDatabase
from .config import Settings
from .instructions import InstructionRegistry
from .runtime_knowledge import KNOWLEDGE_LEVELS, RuntimeKnowledgeRegistry


def manage(database, action, payload):
    kind = payload["kind"]
    if kind == "instruction":
        registry = InstructionRegistry(database)
    else:
        registry = RuntimeKnowledgeRegistry(database, kind=kind)
    if action == "list":
        return {"items": registry.list(), "awareness": sorted(KNOWLEDGE_LEVELS)}
    identifier = payload["identifier"]
    if action == "toggle":
        if type(payload["enabled"]) is not bool:
            raise ValueError("활성 상태를 선택해 주세요.")
        registry.set_enabled(identifier, payload["enabled"])
    elif kind == "instruction":
        (registry.add if action == "add" else registry.edit)(identifier, payload["content"])
    else:
        fields = {key: payload[key] for key in ("content", "keywords", "subjects", "awareness", "timeline")}
        (registry.add if action == "add" else registry.edit)(identifier, **fields)
    return {"item": registry.get(identifier)}


def control_main():
    payload = json.load(sys.stdin)
    database = AdminDatabase(Settings.load().db_path)
    try:
        action = payload.pop("action")
        if action not in {"list", "add", "edit", "toggle"}:
            raise ValueError("지원하지 않는 작업입니다.")
        result = manage(database, action, payload)
        print(json.dumps({"result": result}, ensure_ascii=False))
    except (KeyError, TypeError, ValueError) as exc:
        print(json.dumps({"status_code": 422, "detail": str(exc)}, ensure_ascii=False))
    finally:
        database.close()
