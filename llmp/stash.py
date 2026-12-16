"""Короткоживущие данные между запросами страницы: распознанный текст вложения (до отправки сообщения) и итог фонового запроса.

Текст ещё не обезличен, поэтому на диске он только зашифрованный (secretbox), привязан к владельцу и удаляется: вложение — сразу после
отправки или когда его убрали, всё остальное — по сроку (cleanup вызывают фоновые задачи)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import time
from pathlib import Path

from . import paths, secretbox

KEEP_S = {"file": 3 * 3600, "job": 900}
MAX_FILES = 30      # распознанных, но не отправленных вложений на одного пользователя; лишние — самые старые — удаляются
_ID = re.compile(r"[0-9a-f]{32}")


def path_of(kind: str, owner: str, item: str) -> Path | None:
    if not _ID.fullmatch(item):
        return None
    return paths.llm_tmp() / f"{kind}-{hashlib.sha256(owner.encode()).hexdigest()[:32]}-{item}"


def put(kind: str, owner: str, data: dict, item: str | None = None) -> str:
    item = item or secrets.token_hex(16)
    path = path_of(kind, owner, item)
    if path is None:
        raise ValueError("stash id")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(f"{path}.new", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(secretbox.encrypt(json.dumps(data, ensure_ascii=False)))
    os.replace(f"{path}.new", path)
    if kind == "file":
        mine = sorted(path.parent.glob(path.name[:-32] + "*"), key=_age)
        for old in mine[MAX_FILES:]:
            old.unlink(missing_ok=True)
    return item


def get(kind: str, owner: str, item: str) -> dict | None:
    path = path_of(kind, owner, item)
    try:
        return json.loads(secretbox.decrypt(path.read_text())) if path is not None and _age(path) < KEEP_S[kind] else None
    except (OSError, secretbox.SecretError):
        return None


def drop(kind: str, owner: str, item: str) -> None:
    path = path_of(kind, owner, item)
    if path is not None:
        path.unlink(missing_ok=True)


def cleanup() -> None:
    for kind, keep in KEEP_S.items():
        for path in paths.llm_tmp().glob(f"{kind}-*"):
            if _age(path) > keep:
                path.unlink(missing_ok=True)


def _age(path: Path) -> float:
    try:
        return time.time() - path.stat().st_mtime
    except OSError:         # уже удалён другим запросом
        return float("inf")
