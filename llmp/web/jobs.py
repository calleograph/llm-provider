"""Долгие запросы страницы (чтение файла, отправка сообщения, материал проекта) — в фоне.

Одно соединение, молчащее минуту, обрывают прокси, VPN и антивирусы, и браузер показывает «Failed to fetch». Поэтому запрос с заголовком
X-Job отвечает за несколько секунд: либо готовым итогом, либо 202 с ходом работы, а страница спрашивает дальше короткими запросами.
Номер придумывает страница: если оборвался и первый запрос, она узнаёт итог по нему же. Процессов приложения несколько,
поэтому состояние — в файлах: <номер>.run (пульс и ход работы) и зашифрованный итог (llmp/stash.py)."""

from __future__ import annotations

import asyncio
import os
import re
import time
from contextlib import suppress
from pathlib import Path
from typing import Callable

from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from .. import stash
from ..files.base import ocr_progress

WAIT_S = 4          # столько ждёт один запрос страницы
PULSE_S = 5
STALE_S = 30        # пульса нет дольше — процесс, выполнявший запрос, перезапущен
JOB_ID = re.compile(r"[0-9a-f]{32}")
_tasks: set[asyncio.Task] = set()      # цикл событий хранит задачи слабыми ссылками


def _run_file(owner: str, job: str) -> Path:
    path = stash.path_of("job", owner, job)
    return path.with_name(path.name + ".run")


def _spawn(work) -> asyncio.Task:
    task = asyncio.create_task(work)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return task


async def start(owner: str, job: str, work: Callable[[], Response]) -> Response:
    """work — обычный обработчик запроса, выполняется в потоке. Повтор того же номера не запускает работу второй раз."""
    run = _run_file(owner, job)
    run.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.close(os.open(run, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    except FileExistsError:
        return await poll(owner, job)
    _spawn(_execute(owner, job, run, work))
    return await poll(owner, job)


async def _execute(owner: str, job: str, run: Path, work: Callable[[], Response]) -> None:
    def call() -> Response:
        ocr_progress.set(lambda done, total: run.write_text(f"{done} {total}"))
        return work()

    result = {"status": 500, "body": '{"error": "Внутренняя ошибка сервиса. Запрос не выполнен.", "code": "internal"}'}
    background = None
    try:
        task = asyncio.ensure_future(run_in_threadpool(call))
        while not (await asyncio.wait({task}, timeout=PULSE_S))[0]:
            os.utime(run)
        response = task.result()
        background = response.background
        result = {"status": response.status_code, "body": bytes(response.body).decode()}
    finally:
        await run_in_threadpool(stash.put, "job", owner, result, job)
        run.write_text("")      # номер остаётся занятым до очистки: повтор запроса получит итог, а не вторую отправку
    if background is not None:
        await background()


async def poll(owner: str, job: str) -> Response:
    """Итог, если готов; иначе через WAIT_S (или раньше, если сменилась страница) — 202 и ход работы."""
    run, deadline, first = _run_file(owner, job), time.monotonic() + WAIT_S, None
    while True:
        done = await run_in_threadpool(stash.get, "job", owner, job) if stash.path_of("job", owner, job).exists() else None
        if done is not None:
            return Response(done["body"], done["status"], media_type="application/json")
        progress = None
        with suppress(OSError):
            if time.time() - run.stat().st_mtime < STALE_S:
                progress = run.read_text()
        if progress is None:
            return JSONResponse({"error": "Запрос прерван: сервис перезапускался или связь оборвалась. Отправьте ещё раз.", "code": "job_lost"}, 404)
        first = progress if first is None else first
        if progress != first or time.monotonic() > deadline:
            return JSONResponse({"job": job, "progress": [int(n) for n in progress.split()]}, 202)
        await asyncio.sleep(0.1)
