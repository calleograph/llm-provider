"""Контекстное окно модели узнаётся у провайдера, а не остаётся заглушкой 32 000; документ не выпадает из истории чата."""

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


@pytest.mark.parametrize("answer, model, expected", [
    ({"data": [{"id": "gpt-4o"}]}, "gpt-4o", (128_000, "auto")),                                  # OpenAI размер не сообщает
    (HttpResponse(404, "{}"), "claude-haiku-5-5", (200_000, "auto")),                             # шлюз без справочника
    ({"data": []}, "my-local-model", (32000, None)),
    (HttpResponse(200, "не json"), "my-local-model", (32000, None)),
    (HttpResponse(401, "{}"), "claude-haiku-5-5", (32000, None)),                                 # ключ не введён — повторим позже
    (HttpTransportError("timeout", "нет связи"), "claude-haiku-5-5", (32000, None)),
])
def test_window_without_provider_data(answer, model, expected):
    m, conn, _ = _module(answer)
    _model(conn, "openai_compatible", model)
    m.gateway.detect_windows()
    assert _window(conn) == expected


def test_known_window_names():
    assert known_window("anthropic/claude-opus-5-5") == 200_000 and known_window("openai/gpt-5-mini") == 128_000
    assert known_window("gpt-4") is None and known_window("my-claude-clone") is None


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
    assert _window(conn) == (32000, None), "другая модель — окно выясняется заново"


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
