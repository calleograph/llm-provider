"""Контекстное окно модели узнаётся у провайдера, а не остаётся заглушкой; документ не выпадает из истории чата."""

from __future__ import annotations

import json

import pytest

from kit import create_provider, database
from llmp.context.builder import build, tokens
from llmp.http import FakeHttpTransport, HttpResponse, HttpTransportError
from llmp.llm import ProviderRepository
from llmp.llm.adapters import known_window
from llmp.module import LlmModule


def _module(answer):
    conn = database()
    seen = []

    def handle(r):
        seen.append(r)
        if isinstance(answer, Exception):
            raise answer
        return answer if isinstance(answer, HttpResponse) else HttpResponse(200, json.dumps(answer))
    return LlmModule(conn, transport=FakeHttpTransport(handle)), conn, seen


def _model(conn, ptype: str, model: str) -> int:
    pid = create_provider(conn, ptype, ptype)
    conn.execute("UPDATE llm_providers SET model = ? WHERE id = ?", (model, pid))
    conn.execute("UPDATE llm_models SET model = ? WHERE provider_id = ?", (model, pid))
    return pid


def _window(conn):
    return tuple(conn.execute("SELECT context_window, window_state FROM llm_models").fetchone())


def test_anthropic_window_comes_from_models_api():
    m, conn, seen = _module({"id": "claude-haiku-5-5", "max_input_tokens": 1_000_000, "max_tokens": 128_000})
    _model(conn, "anthropic", "claude-haiku-5-5")
    m.gateway.detect_windows()
    assert _window(conn) == (1_000_000, "auto")
    assert seen[0].method == "GET" and seen[0].url == "https://api.anthropic.com/v1/models/claude-haiku-5-5" and "anthropic-version" in seen[0].headers
    m.gateway.detect_windows()
    assert len(seen) == 1, "узнанное окно повторно не запрашивается"


def test_compatible_window_is_the_smallest_reported():
    m, conn, seen = _module({"data": [{"id": "other", "context_length": 5000},
                                      {"id": "openai/gpt-4o", "context_length": 400_000, "top_provider": {"context_length": 256_000}}]})
    _model(conn, "openai_compatible", "openai/gpt-4o")
    m.gateway.detect_windows()
    assert _window(conn) == (256_000, "auto") and seen[0].url == "https://polza.ai/api/v1/models"


def test_opencode_window_is_read_from_limit():
    """OpenCode сообщает окно в limit: раньше у DeepSeek Flash оставались 32 000, и документ на 33 000 токенов отклонялся."""
    m, conn, _ = _module({"data": [{"id": "deepseek-v4.1-flash", "limit": {"context": 1_000_000, "output": 384_000}}]})
    _model(conn, "openai_compatible", "deepseek-v4.1-flash")
    m.gateway.detect_windows()
    assert _window(conn) == (1_000_000, "auto")
    parse = m.gateway.adapters.get("openai_compatible").parse_window
    assert parse({"data": [{"id": "x", "limit": {"context": 400_000, "input": 272_000, "output": 128_000}}]}, "x") == 272_000
    assert parse({"data": [{"id": "x", "limit": None}]}, "x") is None and parse({"data": [{"id": "x", "limit": {"context": 0}}]}, "x") is None


@pytest.mark.parametrize("answer, model, expected", [
    ({"data": [{"id": "gpt-4o"}]}, "gpt-4o", (128_000, "auto")),                                  # OpenAI размер не сообщает
    (HttpResponse(404, "{}"), "claude-haiku-5-5", (200_000, "auto")),                             # шлюз без справочника
    ({"data": []}, "my-local-model", (200_000, None)),
    (HttpResponse(200, "не json"), "my-local-model", (200_000, None)),
    (HttpResponse(401, "{}"), "claude-haiku-5-5", (200_000, None)),                               # ключ не введён — повторим позже
    (HttpTransportError("timeout", "нет связи"), "claude-haiku-5-5", (200_000, None)),
])
def test_window_without_provider_data(answer, model, expected):
    m, conn, _ = _module(answer)
    _model(conn, "openai_compatible", model)
    m.gateway.detect_windows()
    assert _window(conn) == expected


def test_known_window_names():
    assert known_window("anthropic/claude-opus-5-5") == 200_000 and known_window("openai/gpt-5-mini") == 128_000
    assert known_window("gpt-4") is None and known_window("my-claude-clone") is None
    assert known_window("deepseek-v4-flash") == known_window("deepseek/deepseek-v4.1-flash") == 1_000_000 and known_window("deepseek-v4-flash-free") == 200_000
    assert known_window("deepseek-r1:8b") is None and known_window("qwen3-8b") is None, "локальная модель: окно задаёт свой сервер"


def test_manual_window_is_never_replaced_and_model_change_resets_auto():
    m, conn, seen = _module({"max_input_tokens": 1_000_000})
    pid = _model(conn, "anthropic", "claude-haiku-5-5")
    mid = m.models.default_for(pid)
    data = {"model": "claude-haiku-5-5", "display_name": "H", "context_window": 32000, "max_output_tokens": 2048, "priority": 1, "is_enabled": 1}
    m.models.update(mid, data)
    m.gateway.detect_windows()
    assert _window(conn) == (32000, "manual") and not seen
    m.models.update(mid, {**data, "context_window": 0})
    m.gateway.detect_windows()
    m.models.update(mid, {**data, "context_window": 0, "display_name": "Другое имя"})
    assert _window(conn) == (1_000_000, "auto"), "пустое поле при той же модели не сбрасывает узнанное"
    row = dict(conn.execute("SELECT * FROM llm_providers").fetchone())
    ProviderRepository(conn).update(pid, {**row, "model": "claude-haiku-9"}, None, False)
    assert _window(conn) == (200_000, None), "другая модель — окно выясняется заново"


def test_document_stays_in_history_beyond_the_cap():
    doc = "приказ " * 12_000   # ~84 000 знаков — больше потолка истории 60 000
    history = [{"id": 1, "role": "user", "content": doc, "attachment": True}, {"id": 2, "role": "assistant", "content": "Это приказ."}]
    cap = 24_000
    plan = build(1_000_000, 2048, {}, [], history, "А кто ответственный?", None, None, cap)
    assert [m["content"] for m in plan["messages"]][0] == doc and plan["report"]["history_dropped"] == 0
    chat = [{"id": i, "role": "user", "content": "слово " * 2000} for i in range(1, 20)]
    plan = build(1_000_000, 2048, {}, [], chat, "Дальше", None, None, cap)
    assert plan["report"]["history"] <= cap, "обычная переписка — по-прежнему в пределах потолка"
    plan = build(32_000, 2048, {}, [], history, "А кто ответственный?", None, None, cap)
    assert plan["report"]["history_dropped"] == 1 and tokens(doc) > 28_352, "в малое окно документ не помещается"


@pytest.mark.parametrize("model, window, state, expected", [
    ("anthropic/claude-haiku-5.5", 1_000_000, "auto", 8192),
    ("openai/gpt-5-mini", 32000, None, 8192),               # окно ещё не выяснено
    ("claude-3-haiku-20240307", 200_000, "auto", 2048),     # предел самой модели — 4096
    ("gpt-4-turbo", 128_000, "auto", 2048),
    ("qwen3-8b", 16_000, "manual", 2048),
    ("my-local-model", 128_000, "manual", 2048),
])
def test_answer_limit_is_raised_once(model, window, state, expected):
    from llmp import db
    conn = database()
    pid = _model(conn, "openai_compatible", model)
    conn.execute("UPDATE llm_models SET context_window = ?, window_state = ?, max_output_tokens = 2048", (window, state))
    conn.execute("UPDATE llm_providers SET max_tokens = 2048, response_timeout = 120")
    conn.execute("DELETE FROM app_settings WHERE key IN ('output_raised', 'window_raised')")
    db.migrate(conn)
    row = conn.execute("SELECT m.max_output_tokens, p.max_tokens, p.response_timeout FROM llm_models m JOIN llm_providers p ON p.id = m.provider_id WHERE p.id = ?", (pid,)).fetchone()
    assert tuple(row) == (expected, expected, 180 if expected == 8192 else 120)
    conn.execute("UPDATE llm_models SET max_output_tokens = 2048")
    db.migrate(conn)
    assert conn.execute("SELECT max_output_tokens FROM llm_models").fetchone()[0] == 2048, "выбранное администратором после этого не меняется"


def test_small_window_is_not_spent_on_the_answer():
    m, conn, _ = _module({"data": [{"id": "my-local-model", "max_model_len": 8192}]})
    _model(conn, "openai_compatible", "my-local-model")
    conn.execute("UPDATE llm_models SET max_output_tokens = 8192")
    m.gateway.detect_windows()
    assert tuple(conn.execute("SELECT context_window, max_output_tokens FROM llm_models").fetchone()) == (8192, 4096)


def test_old_file_limits_are_raised_once_and_own_values_stay():
    from llmp import db
    conn = database()
    conn.execute("DELETE FROM app_settings WHERE key = 'output_raised'")
    conn.execute("INSERT INTO app_settings (key, value) VALUES ('files_max_upload_mb', '10'), ('files_ocr_max_pages', '40'), ('anon_internal_timeout', '120')")
    conn.execute("UPDATE llm_limit_categories SET storage_mb = 50")
    db.migrate(conn)
    values = dict(tuple(r) for r in conn.execute("SELECT key, value FROM app_settings"))
    assert (values["files_max_upload_mb"], values["files_ocr_max_pages"], values["anon_internal_timeout"]) == ("50", "40", "300")
    assert conn.execute("SELECT storage_mb FROM llm_limit_categories").fetchone()[0] == 500


def test_processes_started_together_migrate_one_by_one(tmp_path):
    import subprocess
    import sys
    from llmp import paths
    code = "import sys; from llmp import db; db.connect(sys.argv[1], migrate_schema=True).close()"
    started = [subprocess.Popen([sys.executable, "-c", code, str(tmp_path / "new.sqlite")], cwd=paths.ROOT, stderr=subprocess.PIPE) for _ in range(6)]
    assert [(p.communicate()[1], p.returncode) for p in started] == [(b"", 0)] * 6


def test_answer_longer_than_window_leaves_room_for_the_question():
    """В подключении указали 200 000 токенов ответа при окне 32 000: доступно было -169 600."""
    from llmp.llm.models import answer_limit
    assert answer_limit({"context_window": 32000, "max_output_tokens": 200_000}) == 16_000
    assert answer_limit({"context_window": 1_000_000, "max_output_tokens": 200_000}) == 200_000


def test_old_placeholder_is_raised_once_and_own_window_stays():
    from llmp import db
    conn = database()
    ids = [create_provider(conn, f"P{i}", "openai_compatible") for i in range(4)]
    for pid, window, state in zip(ids, (32000, 32000, 16000, 64000), (None, "manual", None, "auto")):
        conn.execute("UPDATE llm_models SET context_window = ?, window_state = ? WHERE provider_id = ?", (window, state, pid))
    conn.execute("DELETE FROM app_settings WHERE key = 'window_raised'")
    db.migrate(conn)
    rows = lambda: [tuple(r) for r in conn.execute("SELECT context_window, window_state FROM llm_models ORDER BY provider_id")]  # noqa: E731
    expected = [(200_000, None), (32000, "manual"), (16000, "manual"), (64000, "auto")]
    assert rows() == expected
    db.migrate(conn)
    assert rows() == expected


@pytest.mark.parametrize("message, limit", [
    ("This model's maximum context length is 131072 tokens. However, you requested 190000 tokens", 131072),
    ("This endpoint's maximum context length is 32,768 tokens. However, you requested about 40000", 32768),
    ("prompt is too long: 210000 tokens > 200000 maximum", 200000),
    ("request (9000 tokens) exceeds the available context size (8192 tokens), try increasing it", 8192),
    ("The input token count (1200000) exceeds the maximum number of tokens allowed (1048576).", 1048576),
    ("Prompt contains 40000 tokens and 0 draft tokens, too large for model with 32768 maximum context length", 32768),
    ("context window exceeded: requested 50000 tokens", None),
    ("Request too large: tokens per minute, token limit 6000, requested 9000", None),
])
def test_window_is_read_from_the_refusal(message, limit):
    from llmp.llm.errors import LlmException
    e = LlmException.from_http_status(400, {"error": {"message": message}}, "")
    assert e.error_code == "context_overflow" and e.context_limit() == limit
