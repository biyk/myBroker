# -*- coding: utf-8 -*-
"""Регресс LM-ноги: стрим-ответ, общий бюджет одного вызова и конечная очередь на лок.

Зачем. 09.10 прогон стоял три часа. Одна из причин — зрение: `requests` со
`timeout=(connect, read)` сторожит ПАУЗУ МЕЖДУ БАЙТАМИ, а не время ответа, поэтому
фото, которое модель «переваривала» 2519.2с, было для него легальным, а глобальный
`_lm_lock` всё это время был занят — остальное производство стояло в очереди.
Вторая причина была видна только глазами: строка «ждёт _lm_lock (занят ?)» вралa,
потому что держатель лежал в `threading.local()` — из ЧУЖОЙ нити его не достать.

Тест офлайновый: ни одного обращения к LM Studio, `requests.post` подменён.
    python tests/test_llm_stream.py
"""
import json
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lib import config, llm          # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(f"  [{'OK ' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    if not ok:
        FAILS.append(name)


class _FakeResp:
    """Замена requests.Response: итератор строк SSE + контекст-менеджер."""

    def __init__(self, lines=(), status=200, ctype="text/event-stream; charset=utf-8",
                 body=b"{}", slow_after=0, slow_sec=0.0):
        self._lines = list(lines)
        self.status_code = status
        self.headers = {"Content-Type": ctype}
        self._body = body
        self._slow_after = slow_after
        self._slow_sec = slow_sec

    def iter_lines(self):
        for i, line in enumerate(self._lines):
            if self._slow_after and i == self._slow_after:
                time.sleep(self._slow_sec)
            yield line

    @property
    def content(self):
        return self._body

    @property
    def text(self):
        return self._body.decode("utf-8", "replace") if isinstance(self._body, bytes) else str(self._body)

    def json(self):
        return json.loads(self.text)

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _sse(*pieces):
    """Собрать SSE-поток из кусков текста (так отвечает LM Studio при stream=true)."""
    lines = [b"data: " + json.dumps({"choices": [{"delta": {"content": p}}]}).encode("utf-8")
             for p in pieces]
    lines.append(b"data: [DONE]")
    return lines


def _patch_post(resp_factory):
    """Подменить requests.post в модуле llm. Возвращает функцию-восстановитель."""
    real = llm.requests.post
    seen = {"payloads": []}

    def fake_post(url, json=None, timeout=None, stream=False, **kw):
        seen["payloads"].append({"url": url, "json": json, "timeout": timeout,
                                 "stream": stream})
        return resp_factory(seen["payloads"])
    llm.requests.post = fake_post

    def restore():
        llm.requests.post = real
    return restore, seen


# ---------------------------------------------------------------- 1. стрим
def test_stream_assembles_answer():
    """SSE-ответ собирается целиком из delta-кусков, usage не теряется."""
    restore, seen = _patch_post(lambda p: _FakeResp(_sse("прив", "ет", " 42")))
    old_budget = config.LM_TOTAL_BUDGET
    config.LM_TOTAL_BUDGET = 0                     # без бюджета — чистый парсинг
    try:
        out = llm._llm_chat_locked("тест", 100, 0.1)
        check("стрим собран в один ответ", out == "привет 42", repr(out))
        check("запрос ушёл со stream=true",
              seen["payloads"] and seen["payloads"][0]["stream"] is True,
              str(seen["payloads"][:1]))
    finally:
        config.LM_TOTAL_BUDGET = old_budget
        restore()


def test_non_stream_server_still_works():
    """Сервер без stream (обычный JSON) — старое поведение, регресса нет."""
    body = json.dumps({"choices": [{"message": {"content": "обычный JSON"}}]}).encode()
    restore, _ = _patch_post(lambda p: _FakeResp(body=body, ctype="application/json"))
    old_budget = config.LM_TOTAL_BUDGET
    config.LM_TOTAL_BUDGET = 0
    try:
        out = llm._llm_chat_locked("тест", 100, 0.1)
        check("ответ без event-stream разбирается", out == "обычный JSON", repr(out))
    finally:
        config.LM_TOTAL_BUDGET = old_budget
        restore()


def _sse_pieces(*deltas):
    """SSE-поток из произвольных delta-кусков (так проверяется раздельность
    content и reasoning_content)."""
    lines = [b"data: " + json.dumps({"choices": [{"delta": d}]}).encode("utf-8")
             for d in deltas]
    lines.append(b"data: [DONE]")
    return lines


def test_reasoning_is_not_glued_to_answer():
    """Стрим не должен склеивать «ход мыслей» с ответом: старый не-стрим брал content.

    Живой прогон (temp/probe_lm_stream.py) показал, что reasoning_content приходит
    ОТДЕЛЬНЫМИ чанками — если складывать их в ту же кучу, в описании вложения
    начнёт жить болтовня модели вместо ответа."""
    lines = _sse_pieces({"reasoning_content": "думаю, думаю..."},
                        {"content": "ответ"},
                        {"content": " 42"})
    restore, _ = _patch_post(lambda p: _FakeResp(lines))
    old_budget = config.LM_TOTAL_BUDGET
    config.LM_TOTAL_BUDGET = 0
    try:
        out = llm._llm_chat_locked("тест", 100, 0.1)
        check("ответ собран из content без размышления", out == "ответ 42", repr(out))

        lines2 = _sse_pieces({"reasoning_content": "только мысли"})
        restore2, _ = _patch_post(lambda p: _FakeResp(lines2))
        try:
            out2 = llm._llm_chat_locked("тест", 100, 0.1)
        finally:
            restore2()
        check("если content пустой — берём reasoning_content", out2 == "только мысли",
              repr(out2))
    finally:
        config.LM_TOTAL_BUDGET = old_budget
        restore()


def test_reasoning_effort_only_for_text():
    """ТЕКСТУ в LM ставится reasoning_effort, ЗРЕНИЮ (список) — нет.

    Замер 21.10 (temp/probe_nothink.py, run_20261021_163553): с thinking qwen3.6 на
    текстовом промпте гонки сжигала всю генерацию на ход мыслей и обрывалась по
    потолку токенов ДО заполненных 5 строк (finish=length, content=0 зн.) —
    race_no_answer, а сигналы уходили в TARGETS без цены (потерянные 560/940).
    `thinking: {"type": "disabled"}` LM Studio игнорирует (проверено тем же зондом),
    работает именно `reasoning_effort`: 5.7с / 67 токенов / finish=stop / target=560."""
    body = json.dumps({"choices": [{"message": {"content": "ОК"}}]}).encode()
    restore, seen = _patch_post(lambda p: _FakeResp(body=body, ctype="application/json"))
    old_budget = config.LM_TOTAL_BUDGET
    old_effort = config.LM_REASONING_EFFORT
    config.LM_TOTAL_BUDGET = 0
    config.LM_REASONING_EFFORT = "none"
    try:
        def sent():
            return seen["payloads"][-1]["json"]

        llm.llm_chat("текстовый промпт")
        check("тексту ставится reasoning_effort из config",
              sent().get("reasoning_effort") == "none", str(sent()))

        llm.llm_chat([{"type": "text", "text": "опиши картинку"}])
        check("зрению (список) reasoning_effort НЕ навязывается",
              "reasoning_effort" not in sent(), str(sent()))

        config.LM_REASONING_EFFORT = ""
        llm.llm_chat("текст при выключенном рычаге")
        check("пустой рычаг = параметр не отправляется вовсе",
              "reasoning_effort" not in sent(), str(sent()))

        llm.llm_chat("текст с явным режимом", reasoning_effort="low")
        check("явный аргумент перекрывает config",
              sent().get("reasoning_effort") == "low", str(sent()))
    finally:
        config.LM_TOTAL_BUDGET = old_budget
        config.LM_REASONING_EFFORT = old_effort
        restore()


# ---------------------------------------------------------------- 2. бюджет
def test_budget_caps_one_call():
    """Медленный ответ обрывается на LM_TOTAL_BUDGET, а не держит лок вечно."""
    # второй чанк появляется через 1.2с, бюджет — 1с: ответ должен быть оборван
    resp = lambda _p: _FakeResp(_sse("первый", "второй"), slow_after=1, slow_sec=1.2)
    restore, _ = _patch_post(resp)
    old = (config.LM_TOTAL_BUDGET, config.LM_ATTEMPTS, config.LM_RETRY_PAUSE,
           config.LM_RELOAD_PAUSE)
    config.LM_TOTAL_BUDGET = 1
    config.LM_ATTEMPTS = 3          # ретраи не должны превратить 1с в 3с + паузы
    config.LM_RETRY_PAUSE = 5
    config.LM_RELOAD_PAUSE = 20
    try:
        t0 = time.perf_counter()
        err = None
        try:
            llm._llm_chat_locked("тест", 100, 0.1)
        except Exception as e:
            err = f"{type(e).__name__}: {e}"
        dt = time.perf_counter() - t0
        check("медленный ответ обрезан по бюджету", err is not None and "BUDGET" in err.upper(),
              str(err))
        check("вызов уложился в бюджет (не держит лок часами)", dt < 3.0, f"{dt:.2f}с")
        check("после исчерпания бюджета ретраев нет",
              "бюджет" in (err or "").lower() or "BUDGET" in (err or "").upper(), str(err))
    finally:
        (config.LM_TOTAL_BUDGET, config.LM_ATTEMPTS, config.LM_RETRY_PAUSE,
         config.LM_RELOAD_PAUSE) = old
        restore()


# ---------------------------------------------------------------- 3. лок
def test_lock_holder_visible_across_threads():
    """Кто держит лок — видно из ЧУЖОЙ нити (раньше threading.local врал: «занят ?»)."""
    with llm._lm_lock:
        llm._lm_set_owner("MainThread")
        try:
            box = {}

            def other():
                box["st"] = llm.lm_lock_state()
            t = threading.Thread(target=other, name="agent0", daemon=True)
            t.start()
            t.join(5)
        finally:
            llm._lm_clear_owner()
    st = box.get("st") or {}
    check("держатель лока виден из другой нити", st.get("holder") == "MainThread", str(st))
    check("лок помечен занятым", st.get("locked") is True, str(st))


def test_lock_queue_is_bounded():
    """Очередь на лок конечна: не дождались — исключение с причиной, а не вечное молчание."""
    old = config.LM_QUEUE_TIMEOUT
    config.LM_QUEUE_TIMEOUT = 1
    with llm._lm_lock:
        llm._lm_set_owner("MainThread")
        try:
            t0 = time.perf_counter()
            err = None
            try:
                llm.llm_chat("тест")
            except TimeoutError as e:
                err = str(e)
            dt = time.perf_counter() - t0
            check("ожидание лока LM ограничено таймаутом",
                  err is not None and "LM_QUEUE_TIMEOUT" in err, str(err))
            check("имя держателя названо в сообщении об ошибке",
                  "MainThread" in (err or ""), str(err))
            check("просрочка наступила примерно по таймауту", dt < 3.0, f"{dt:.2f}с")
        finally:
            llm._lm_clear_owner()
    config.LM_QUEUE_TIMEOUT = old


def main():
    print("=== test_llm_stream: стрим LM, общий бюджет и очередь на лок ===")
    test_stream_assembles_answer()
    test_non_stream_server_still_works()
    test_reasoning_is_not_glued_to_answer()
    test_reasoning_effort_only_for_text()
    test_budget_caps_one_call()
    test_lock_holder_visible_across_threads()
    test_lock_queue_is_bounded()
    print()
    if FAILS:
        print(f"ПРОВАЛЕНО: {len(FAILS)} — {', '.join(FAILS)}")
        print("Смотри lib/llm.py: _lm_request (стрим), LM_TOTAL_BUDGET в _llm_chat_locked, "
              "lm_lock_state/_lm_lock_acquire в llm_chat.")
        return 1
    print("ВСЁ ЗЕЛЕНО")
    return 0


if __name__ == "__main__":
    sys.exit(main())
