"""SQLite: подключение и миграции. Схема и порядок шагов — llmp/schema.py (как у версии 1.x).

Миграции выполняются при старте процесса (не на каждом запросе) и на готовой БД ничего не пишут: колонки
проверяются чтением PRAGMA table_info, начальные данные — запросом EXISTS. Поэтому запуск рядом с работающим
экземпляром не ждёт чужую запись."""

from __future__ import annotations

import fcntl
import os
import re
import sqlite3
import time
from pathlib import Path

from . import paths
from .schema import STEPS

BUSY_TIMEOUT_S = 30


def now_iso() -> str:
    """Формат gmdate('c') PHP: 2026-11-15T10:00:00+00:00 — тот же, что в уже сохранённых строках."""
    return time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())


def connect(path: Path | str | None = None, *, migrate_schema: bool = False) -> sqlite3.Connection:
    p = str(path or paths.database())
    if not migrate_schema or p == ":memory:":
        return _open(p, migrate_schema)
    with open(p + ".migrate", "w") as lock:      # процессы приложения стартуют разом: без очереди второй падал на смене журнала или уже добавленной колонке
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _open(p, True)


def _open(p: str, migrate_schema: bool) -> sqlite3.Connection:
    is_new = p != ":memory:" and not os.path.exists(p)
    try:
        conn = sqlite3.connect(p, timeout=BUSY_TIMEOUT_S, isolation_level=None, check_same_thread=False)
    except sqlite3.Error as exc:
        raise RuntimeError("Не удалось открыть хранилище настроек.") from exc
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # переключение в WAL берёт блокировку: при старте нескольких воркеров сразу — «database is locked»; уже включённый режим не трогаем
    if p != ":memory:" and conn.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
        conn.execute("PRAGMA journal_mode = WAL")
    if is_new:
        try:
            os.chmod(p, 0o660)
        except OSError:
            pass
    if migrate_schema:
        migrate(conn)
    return conn


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def migrate(conn: sqlite3.Connection) -> None:
    for step in STEPS:
        kind = step[0]
        if kind == "sql":
            conn.execute(step[1])
        elif kind == "column":
            table, definition = step[1], step[2]
            if definition.split()[0] not in _columns(conn, table):
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {definition}")
        elif kind == "seed":
            SEEDS[step[1]](conn)


def _seed_default_limit_category(conn: sqlite3.Connection) -> None:
    """Категория «Базовый» из прежних общих настроек лимита — только если категорий ещё нет."""
    if conn.execute("SELECT EXISTS (SELECT 1 FROM llm_limit_categories)").fetchone()[0]:
        return
    get = lambda k: (r[0] if (r := conn.execute("SELECT value FROM app_settings WHERE key = ?", (k,)).fetchone()) else None)  # noqa: E731
    period = get("llm_chat_limit_period")
    period = period if period in ("day", "week", "month", "none") else "day"
    raw = get("llm_chat_limit_tokens")
    tokens = None if period == "none" else max(0, int(raw) if raw not in (None, "") else 10_000_000)
    now = now_iso()
    conn.execute(
        "INSERT INTO llm_limit_categories (name, period, tokens, storage_mb, is_default, created_at, updated_at) VALUES (?, ?, ?, 500, 1, ?, ?)",
        ("Базовый", period, tokens, now, now),
    )


def _seed_raised_limits(conn: sqlite3.Connection) -> None:
    """2.4.0: прежние значения по умолчанию (300 000 в день, 200 000 на чат) поднимаются один раз; выбранное администратором после этого не трогаем."""
    if conn.execute("SELECT EXISTS (SELECT 1 FROM app_settings WHERE key = 'limits_raised')").fetchone()[0]:
        return
    with transaction(conn):
        conn.execute("INSERT OR IGNORE INTO app_settings (key, value) VALUES ('limits_raised', '1')")
        conn.execute("UPDATE llm_limit_categories SET tokens = 10000000 WHERE name = 'Базовый' AND period = 'day' AND tokens = 300000")
        conn.execute("UPDATE app_settings SET value = '2000000' WHERE key = 'llm_chat_chat_token_limit' AND value = '200000'")


DEFAULT_WINDOW = 200_000   # окно модели, пока оно не известно; настоящее узнают LlmGateway.detect_windows() и отказ самого провайдера


def _seed_raised_window(conn: sqlite3.Connection) -> None:
    """2.4.2: прежняя заглушка 32 000 не вмещала обычный документ. Другое число без отметки ввёл администратор (до 2.4.0 отметки не было) — оно остаётся."""
    if conn.execute("SELECT EXISTS (SELECT 1 FROM app_settings WHERE key = 'window_raised')").fetchone()[0]:
        return
    with transaction(conn):
        conn.execute("INSERT OR IGNORE INTO app_settings (key, value) VALUES ('window_raised', '1')")
        conn.execute("UPDATE llm_models SET window_state = 'manual' WHERE window_state IS NULL AND context_window <> 32000")
        conn.execute("UPDATE llm_models SET context_window = ? WHERE window_state IS NULL", (DEFAULT_WINDOW,))


def seed_default_models(conn: sqlite3.Connection) -> None:
    """Каждому провайдеру без моделей — модель по умолчанию из его полей model/max_tokens (переход со схемы «провайдер = модель»)."""
    if not conn.execute(
        "SELECT EXISTS (SELECT 1 FROM llm_providers p WHERE NOT EXISTS (SELECT 1 FROM llm_models m WHERE m.provider_id = p.id))"
    ).fetchone()[0]:
        return
    now = now_iso()
    conn.execute(
        "INSERT INTO llm_models (provider_id, model, display_name, context_window, max_output_tokens, is_default, created_at, updated_at) "
        "SELECT p.id, p.model, p.model, ?, p.max_tokens, 1, ?, ? FROM llm_providers p "
        "WHERE NOT EXISTS (SELECT 1 FROM llm_models m WHERE m.provider_id = p.id)",
        (DEFAULT_WINDOW, now, now),
    )


def _seed_dlp_rules(conn: sqlite3.Connection) -> None:
    from .chat.dlp import BUILTIN, seed_builtin
    if conn.execute("SELECT COUNT(*) FROM dlp_rules WHERE builtin_key IS NOT NULL").fetchone()[0] < len(BUILTIN):
        seed_builtin(conn)


def _seed_outbound_index(conn: sqlite3.Connection) -> None:
    """Записи телеметрии, сделанные до появления поиска и DLP, — в индекс один раз."""
    if conn.execute("SELECT EXISTS (SELECT 1 FROM app_settings WHERE key = 'telemetry_index_version')").fetchone()[0]:
        return
    from .chat.telemetry import Telemetry
    Telemetry(conn).reindex_all()
    conn.execute("INSERT INTO app_settings (key, value) VALUES ('telemetry_index_version', '1') ON CONFLICT(key) DO NOTHING")


def _seed_conversation_tokens(conn: sqlite3.Connection) -> None:
    """Счётчик расхода чата для уже существующих диалогов: сумма списаний по ответам (llm_messages.tokens), один раз."""
    if conn.execute("SELECT EXISTS (SELECT 1 FROM app_settings WHERE key = 'conversation_tokens_version')").fetchone()[0]:
        return
    conn.execute("UPDATE llm_conversations SET tokens_spent = COALESCE((SELECT SUM(tokens) FROM llm_messages "
                 "WHERE conversation_id = llm_conversations.id AND role = 'assistant'), 0)")
    conn.execute("INSERT INTO app_settings (key, value) VALUES ('conversation_tokens_version', '1') ON CONFLICT(key) DO NOTHING")


# Семейства, которые заведомо отдают ответ от 8192 токенов; у старых (claude-3-haiku, gpt-4-turbo) предел 4096, и больший запрос они отклоняют.
_LONG_OUTPUT = re.compile(r"(^|/)(claude-(?!3-(haiku|opus|sonnet))|gpt-4o(?!-2024-05-13)|gpt-4\.1|gpt-5|o[134](-|$)|gemini-[2-9]|deepseek-|grok-[3-9]|qwen3|glm-[4-9]|kimi-k)")


def _seed_raised_output(conn: sqlite3.Connection) -> None:
    """2.4.1: прежние 2048 токенов на ответ и 120 с ожидания обрывали развёрнутый ответ (в лимит входит и размышление модели), а пределы
    файлов и материалов проекта были малы для обычных документов. Прежние значения по умолчанию поднимаются один раз."""
    if conn.execute("SELECT EXISTS (SELECT 1 FROM app_settings WHERE key = 'output_raised')").fetchone()[0]:
        return
    with transaction(conn):
        conn.execute("INSERT OR IGNORE INTO app_settings (key, value) VALUES ('output_raised', '1')")
        for key, old, new in (("files_max_upload_mb", "10", "50"), ("files_max_extracted_chars", "200000", "2000000"), ("files_ocr_max_pages", "100", "300"),
                              ("llm_chat_project_sources_max_chars", "30000", "300000"), ("llm_chat_project_sources_max_files", "3", "10"),
                              ("anon_internal_timeout", "120", "300")):
            conn.execute("UPDATE app_settings SET value = ? WHERE key = ? AND value = ?", (new, key, old))
        conn.execute("UPDATE llm_limit_categories SET storage_mb = 500 WHERE name = 'Базовый' AND storage_mb = 50")
        for r in conn.execute("SELECT id, provider_id, model, is_default FROM llm_models WHERE max_output_tokens = 2048 "
                              "AND context_window >= 64000").fetchall():
            if _LONG_OUTPUT.search(str(r["model"]).lower()):
                conn.execute("UPDATE llm_models SET max_output_tokens = 8192 WHERE id = ?", (r["id"],))
                conn.execute("UPDATE llm_providers SET response_timeout = 180 WHERE id = ? AND response_timeout = 120", (r["provider_id"],))
                if r["is_default"]:                      # форма провайдера хранит то же значение и при сохранении вернула бы прежнее
                    conn.execute("UPDATE llm_providers SET max_tokens = 8192 WHERE id = ?", (r["provider_id"],))


SEEDS = {"conversation_tokens": _seed_conversation_tokens, "default_limit_category": _seed_default_limit_category, "default_models": seed_default_models,
         "raised_limits": _seed_raised_limits, "raised_output": _seed_raised_output, "raised_window": _seed_raised_window,
         "dlp_rules": _seed_dlp_rules, "outbound_index": _seed_outbound_index}


class transaction:
    """with transaction(conn): … — BEGIN IMMEDIATE / COMMIT / ROLLBACK; вложенный вызов — точка сохранения."""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self.savepoint: str | None = None

    def __enter__(self) -> sqlite3.Connection:
        if self.conn.in_transaction:
            self.savepoint = f"sp{id(self)}"
            self.conn.execute(f"SAVEPOINT {self.savepoint}")
        else:
            self.conn.execute("BEGIN IMMEDIATE")
        return self.conn

    def __exit__(self, exc_type, exc, tb) -> None:
        if self.savepoint:
            self.conn.execute(f"ROLLBACK TO {self.savepoint}" if exc_type else f"RELEASE {self.savepoint}")
            if exc_type:
                self.conn.execute(f"RELEASE {self.savepoint}")
        else:
            self.conn.execute("ROLLBACK" if exc_type else "COMMIT")
